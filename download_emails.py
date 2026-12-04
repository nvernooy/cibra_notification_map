"""Fetch emails from hubspot and download attachments"""

import os
import re
import json
import requests
import datetime
import pathlib
import shutil
import zipfile
import pdfplumber
from download_gmail import download_gmail_attachments

HUBSPOT_TOKEN = os.environ.get("HUBSPOT_APP_TOKEN")
NOTICE_DIR = "emails"
os.makedirs(NOTICE_DIR, exist_ok=True)
PUBLIC_DIR = "public_part_emails"
os.makedirs(PUBLIC_DIR, exist_ok=True)
EVENTS_DIR = "events_emails"
os.makedirs(EVENTS_DIR, exist_ok=True)
# staging for emails that might be notices redistributed by the applicant
CANDIDATE_DIR = "candidate_emails"

# date from when to find emails
cuttoff_year = 2026
cuttoff_month = 11
cuttoff_day = 20

url = "https://api.hubapi.com/crm/v3/objects/emails"

headers = {
    "Authorization": f"Bearer {HUBSPOT_TOKEN}",
    "Content-Type": "application/json",
}

CACHE_FILE = "email_subject.json"
# email ID -> hs_timestamp, for notices without their own closing date
RECEIVED_CACHE_FILE = "email_received.json"
# candidate emails already checked and rejected, so they aren't downloaded every run
REJECTED_CACHE_FILE = "rejected_emails.json"
# a City land use case ID or a City email (the case officer) in the email or its pdfs
CITY_NOTICE_RE = re.compile(r"\b1500\d{6}\b|capetown\.gov\.za", re.IGNORECASE)

# city events without an event permit code (e.g. "Notice | Festive Lights Switch-On 2026")
EVENT_KEYWORDS = ("festive lights",)


def load_cache(cache_file=CACHE_FILE):
    """Load previously generated texts"""
    try:
        if os.path.exists(cache_file):
            with open(cache_file, "r") as f:
                return json.load(f)
    except:
        pass
    return {}


def save_cache(cache, cache_file=CACHE_FILE):
    """Save the texts"""
    with open(cache_file, "w") as f:
        json.dump(cache, f, indent=2)


def fetch_emails():
    """All hubspot emails since the cutoff, newest first"""
    emails = []
    cutoff = datetime.datetime(
        cuttoff_year, cuttoff_month, cuttoff_day, tzinfo=datetime.timezone.utc
    )
    cutoff_ts = int(cutoff.timestamp() * 1000)
    after = None

    while True:
        # Use filterGroups to only fetch emails after the cutoff date
        payload = {
            "filterGroups": [
                {
                    "filters": [
                        {
                            "propertyName": "hs_timestamp",
                            "operator": "GTE",
                            "value": str(cutoff_ts),
                        },
                    ]
                }
            ],
            "limit": 100,
            "properties": [
                "hs_email_subject",
                "hs_email_text",
                "hs_email_from",
                "hs_email_sender_email",
                "hs_timestamp",
                "hs_attachment_ids",
                "hs_email_to_email",
                "hs_email_cc_email",
                "hs_email_html",
            ],  # properties set data to return
            "sorts": [{"propertyName": "hs_timestamp", "direction": "DESCENDING"}],
        }
        if after:
            payload["after"] = after

        r = requests.post(url + "/search", headers=headers, json=payload)
        r.raise_for_status()
        data = r.json()

        for e in data.get("results", []):
            ts = datetime.datetime.fromisoformat(
                e["properties"]["hs_timestamp"].replace("Z", "+00:00")
            )
            emails.append(e)

        if "paging" not in data or "next" not in data["paging"]:
            break

        # next page
        after = data["paging"]["next"]["after"]

    return emails


FORWARD_RE = re.compile(r"^\s*(?:(?:fwd?|fw)\s*:\s*)+", re.IGNORECASE)


def is_forward(subject):
    return "fwd" in subject.lower() or "fw:" in subject.lower()


def is_excluded(subject, allow_forward=False):
    """Subjects that are never notices"""
    return bool(
        (is_forward(subject) and not allow_forward)
        or re.search(r"\bre\s*:", subject, re.IGNORECASE)
        or "automatic reply" in subject.lower()
        or "panel application" in subject.lower()
        or subject.lower().startswith("form")
        or "membership form" in subject.lower()
        or "[cibra.co.za]" in subject
        or "Sucuri Alert" in subject
        or "Weekly WP Mail SMTP Summary" in subject
        or "[Cape Town City Bowl Ratepayers' and Residents' Association (CIBRA)]" in subject
        or "Notice of Payment" in subject
        # objections sent by CIBRA or residents, including "Notice of No Objection"
        or "objection" in subject.lower()
        or "ignore" in subject.lower()
        or re.search(r"\btest\b", subject, re.IGNORECASE)
        or "afrihost" in subject.lower()
        or "survey" in subject.lower()
        or "report domain" in subject.lower()
        or "web service" in subject.lower()
        or "clientzone" in subject.lower()
        or "heritage portal" in subject.lower()
        or "out for comment" in subject.lower()
        or subject.lower().startswith("recall:")
    )


def classify(subject):
    """Local dir to download an email into, or None if the subject doesn't match"""
    subject = subject.strip()
    if is_excluded(subject):
        return None

    # permit code: "EO26-1386", "EO26 - 1386", or "EO26 - " with the number missing
    if re.search(r"\bE[A-Z]?\d{2}\s*-", subject) or any(k in subject.lower() for k in EVENT_KEYWORDS):
        return EVENTS_DIR

    is_land_use = re.search(r"erf\s+\d+|case\s+\d+|land\s+use", subject, re.IGNORECASE)
    if (subject.lower().startswith("public notice") and not is_land_use) or (re.search(r"public\s+participation|consultation", subject, re.IGNORECASE) or re.search(r"W77|WCP", subject, re.IGNORECASE) or re.search(r"(?=.*HIA)(?=.*comment)", subject, re.IGNORECASE) or ("public auction" in subject.lower()) or ("have your say" in subject.lower())):
        return PUBLIC_DIR

    has_notice = re.search(r"notice", subject, re.IGNORECASE)
    has_erf = re.search(r"erf\s+\d+", subject, re.IGNORECASE)
    has_case = re.search(r"case\s+\d+", subject, re.IGNORECASE)
    has_land_use = re.search(r"land\s+use", subject, re.IGNORECASE)
    if has_notice or has_land_use or (has_erf and has_case):
        return NOTICE_DIR
    return None


def is_candidate(subject):
    """Subjects that might be a City notice redistributed by the applicant's architect, either
    in their own email ("Erf 1111, 13 Ludlow Road, Vredehoek") or forwarded ("FW: ..."):
    only the content can tell"""
    if is_forward(subject):
        stripped = FORWARD_RE.sub("", subject)
        return (not is_excluded(subject, allow_forward=True)
                # "notice" alone also matches forwarded traffic/event notices
                and re.search(r"\berf\s+\d+|\bcase\s+(?:id\s*:?\s*)?\d+", stripped, re.IGNORECASE))
    return not is_excluded(subject) and not classify(subject) and re.search(r"\berf\s+\d+", subject, re.IGNORECASE)


def known_case_ids():
    """Case IDs in the subjects of notices already downloaded"""
    subjects = load_cache()
    return {
        case_id
        for email_id in os.listdir(NOTICE_DIR)
        for case_id in re.findall(r"\b1500\d{6}\b", subjects.get(email_id, ""))
    }


def has_city_notice(email_dir, email_text):
    if CITY_NOTICE_RE.search(email_text or ""):
        return True
    for pdf_file in pathlib.Path(email_dir).glob("*.pdf"):
        try:
            with pdfplumber.open(pdf_file) as pdf:
                text = "\n".join((page.extract_text() or "") for page in pdf.pages[:3])
        except Exception as e:
            print(f"{pdf_file}: WARNING - could not read pdf: {e}")
            continue
        if CITY_NOTICE_RE.search(text):
            return True
    return False


def check_candidate(email, subject):
    """Download a candidate email and move it to the noticeboard if it holds a City notice"""
    email_id = email["id"]
    rejected = load_cache(REJECTED_CACHE_FILE)
    if email_id in rejected or os.path.exists(os.path.join(NOTICE_DIR, email_id)):
        return

    extract_urls(email, CANDIDATE_DIR)
    email_dir = os.path.join(CANDIDATE_DIR, email_id)
    props = email["properties"]
    email_text = props.get("hs_email_text") or props.get("hs_email_html") or ""
    # forwards of a notice we already got straight from the City
    duplicate = set(re.findall(r"\b1500\d{6}\b", f"{subject}\n{email_text}")) & known_case_ids()
    if not duplicate and has_city_notice(email_dir, email_text):
        print(f"redistributed City notice: {subject}")
        subjects = load_cache()
        subjects[email_id] = subject
        save_cache(subjects)
        save_received(email)
        shutil.move(email_dir, os.path.join(NOTICE_DIR, email_id))
    else:
        rejected[email_id] = subject
        save_cache(rejected, REJECTED_CACHE_FILE)
        shutil.rmtree(email_dir, ignore_errors=True)


def is_panel(email):
    """Emails to the CIBRA panel are heritage/architecture reviews, never City notices"""
    props = email["properties"]
    recipients = f"{props.get('hs_email_to_email') or ''};{props.get('hs_email_cc_email') or ''}"
    return "panel@cibra.co.za" in recipients.lower()


def list_emails():
    """Use hubspot api to find emails matching filters"""
    for email in fetch_emails():
        if is_panel(email):
            continue
        subject = (email["properties"].get("hs_email_subject") or "").strip()
        directory = classify(subject)
        if directory:
            download_email(email, subject, directory)
        elif is_candidate(subject):
            try:
                check_candidate(email, subject)
            except Exception as e:
                print(f"Error checking {subject}: {e}")


def list_skipped():
    """Dry run: print the subjects since the cutoff that list_emails ignores"""
    for email in fetch_emails():
        props = email["properties"]
        subject = (props.get("hs_email_subject") or "").strip()
        if not is_panel(email) and not classify(subject):
            flag = "  [checked for a City notice]" if is_candidate(subject) else ""
            print(f"{props['hs_timestamp'][:10]}  {email['id']}  {subject}{flag}")


def save_received(email):
    received = load_cache(RECEIVED_CACHE_FILE)
    received[email["id"]] = email["properties"]["hs_timestamp"]
    save_cache(received, RECEIVED_CACHE_FILE)


def download_email(email, subject, directory):
    # print(f"Matched Email {email["id"]}:\t{subject}")

    # store id and subject line
    subjects_list = load_cache()
    subjects_list[email["id"]] = subject
    save_cache(subjects_list)
    save_received(email)

    try:
        # download the attachments
        extract_urls(email, directory)
    except Exception as e:
        print(f"Error downloading from {subject}")
        import traceback
        traceback.print_exc()


def extract_urls(email, directory):
    """Get the attachment urls from the email body or the attachment files"""
    email_text = email["properties"].get("hs_email_text")
    if not email_text:
        email_text = email["properties"].get("hs_email_html") or ""
    email_id = email["id"]
    email_dir = os.path.join(directory, email_id)

    dir_exists = os.path.exists(email_dir)
    downloaded = False
    failed = []
    # Extract only the BigFilesAccess download URL if it exists in the text
    zip_url_match = re.search(
        r"https://web1\.capetown\.gov\.za/web1/BigFilesAccess/DownloadBigFile\.aspx\?file=[a-f0-9\-]+",
        email_text,
    )
    # zip emails are only fetched once; hubspot attachments are retried per file below
    if dir_exists and (zip_url_match or not email["properties"].get("hs_attachment_ids")):
        return

    if zip_url_match:
        url = zip_url_match.group(0)
        try:
            file_res = requests.get(url)
            file_res.raise_for_status()

            os.makedirs(email_dir, exist_ok=True)
            # download zip file
            filename = os.path.join(email_dir, "attachments.zip")

            with open(filename, "wb") as out:
                out.write(file_res.content)
            # print(f"  → Downloaded from zip {filename}")
            # extract zip file
            downloaded = unzip_files(f"{email_dir}/attachments.zip")
        except Exception as e:
            print(f"  → Failed to download {url}: {e}")

    # fallback - try downloading attachments on email
    if email["properties"].get("hs_attachment_ids"):
        attachment_ids = email["properties"]["hs_attachment_ids"].split(";")

        for fid in attachment_ids:
            file_id = fid.strip()
            if not file_id:
                continue

            # Get file metadata and signed URL
            try:
                filename = email_dir
                res = requests.get(
                    f"https://api.hubapi.com/files/v3/files/{file_id}/signed-url",
                    headers=headers,
                )
                res.raise_for_status()
                data = res.json()
                url = data.get("url")
                name = data.get("name", f"file_{file_id}")
                filename = f'{name}.{data.get("extension", "pdf")}'

                if not url:
                    print(f"  → No signed URL for {file_id}")
                    continue
                # check for zip and attachement overlap
                filename = os.path.join(email_dir, filename)
                if os.path.exists(filename):
                    downloaded = True
                    continue

                # Download file
                f_res = requests.get(url)
                f_res.raise_for_status()
                # Create email-specific directory
                os.makedirs(email_dir, exist_ok=True)
                with open(filename, "wb") as out:
                    out.write(f_res.content)
                # print(f"  → Downloaded from cdn {name}")
                downloaded = True
            except requests.exceptions.HTTPError as err:
                failed.append((file_id, filename, err))
                continue

    if failed:
        gmail_paths = []
        try:
            props = email["properties"]
            timestamp = datetime.datetime.fromisoformat(props["hs_timestamp"].replace("Z", "+00:00"))
            gmail_paths = download_gmail_attachments(props.get("hs_email_subject") or "", timestamp, email_dir)
        except Exception as e:
            print(f"  → Gmail fallback failed for {email_dir}: {e}")
        if gmail_paths:
            downloaded = True
        for file_id, filename, err in failed:
            if os.path.exists(filename) or gmail_paths:
                continue
            print(
                f"  → WARNING: Failed to download attachment {file_id} for {email_dir}: {err}\n"
                f"    Download it manually from HubSpot and save it as: "
                f"{filename if filename != email_dir else email_dir + '/<original name>.pdf'}"
            )

    # no attachments (e.g. link-only public participation emails): save the body
    # so processing can fall back to the subject/body and any website link
    if not downloaded and email_text:
        os.makedirs(email_dir, exist_ok=True)
        with open(os.path.join(email_dir, "body.txt"), "w", encoding="utf-8") as out:
            out.write(email_text)


def unzip_files(filename):
    """Unzip downloaded zip file"""
    if not os.path.exists(filename):
        return

    extract_dir = os.path.dirname(filename)
    with zipfile.ZipFile(filename, "r") as z:
        members = [m for m in z.namelist() if m and m.strip()]
        if not members:
            return

        # Determine if the archive has a single top-level directory
        first_components = {m.split("/", 1)[0] for m in members}
        strip_top_level = False
        top_level = None
        if len(first_components) == 1:
            top_level = next(iter(first_components))
            # if the top_level entry corresponds to a bare file (no '/'), don't strip
            # we only strip when members are inside that top-level dir (i.e., contain '/')
            if any("/" in m for m in members):
                strip_top_level = True

        # Build list of target paths (after optional stripping) and check if already present
        targets = []
        for m in members:
            target_rel = m
            if strip_top_level:
                # remove leading "top_level/" prefix
                if m.startswith(top_level + "/"):
                    target_rel = m[len(top_level) + 1 :]
                else:
                    # unexpected - keep as-is
                    target_rel = m
            if not target_rel:
                continue
            target_path = os.path.normpath(os.path.join(extract_dir, target_rel))
            targets.append(target_path)

        # If any of the targets already exist, assume archive already extracted -> do nothing
        if any(os.path.exists(t) for t in targets):
            return True

        # Safe extraction: avoid zip-slip by validating final path starts with extract_dir
        for zi in z.infolist():
            m = zi.filename
            if not m or not m.strip():
                continue

            if strip_top_level and m.startswith(top_level + "/"):
                m_rel = m[len(top_level) + 1 :]
            else:
                m_rel = m

            if not m_rel:
                # this was the top-level directory entry; skip
                continue

            dest_path = os.path.normpath(os.path.join(extract_dir, m_rel))
            if not dest_path.startswith(
                os.path.normpath(extract_dir) + os.sep
            ) and dest_path != os.path.normpath(extract_dir):
                # unsafe path (zip-slip) - skip
                continue

            if zi.is_dir():
                os.makedirs(dest_path, exist_ok=True)
                continue

            # ensure parent dir exists
            parent = os.path.dirname(dest_path)
            if parent:
                os.makedirs(parent, exist_ok=True)

            # write file from archive to destination
            with z.open(zi, "r") as src, open(dest_path, "wb") as dst:
                while True:
                    chunk = src.read(8192)
                    if not chunk:
                        break
                    dst.write(chunk)
    # cleanup zip
    os.remove(filename)
    return True

if __name__ == "__main__":
    list_emails()
