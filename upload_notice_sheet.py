"""Upload the most recent notice csv to a new tab in the notifications spreadsheet"""

import csv
import os
import re
import sys
from pathlib import Path

from upload_gdrive import authenticate

SPREADSHEET_ID = os.environ["NOTICE_SPREADSHEET_ID"]
# sheet column -> csv column, unmapped columns are filled in by hand
SHEET_COLUMNS = {
    "Address": "Address",
    "Objection / comments document": None,
    "Additional docs": None,
    "Closing Date": "Closing Date",
    "View Application": "View Application",
    "Objection": None,
    "No objection": None,
    "Response/Feedback": None,
    "Case Number": "Case Number",
    "MPT date": None,
}
CAPE_TOWN_SUFFIX = re.compile(r",?\s*Cape Town\s*$", re.IGNORECASE)


def latest_notice_csv(directory="."):
    # ISO dates in the filename sort chronologically
    files = sorted(Path(directory).glob("notice_*.csv"))
    if not files:
        sys.exit("No notice_*.csv found")
    return files[-1]


def read_rows(csv_path):
    with open(csv_path, encoding="utf-8", newline="") as f:
        records = list(csv.DictReader(f))
    rows = [list(SHEET_COLUMNS)]
    for record in records:
        record["Address"] = CAPE_TOWN_SUFFIX.sub("", record.get("Address", ""))
        rows.append([record.get(src, "") if src else "" for src in SHEET_COLUMNS.values()])
    return rows


def get_or_create_sheet(service, title):
    """Return the sheet ID of the tab with this title, creating it if needed."""
    meta = service.spreadsheets().get(spreadsheetId=SPREADSHEET_ID, fields="sheets.properties").execute()
    for sheet in meta.get("sheets", []):
        props = sheet["properties"]
        if props["title"] == title:
            return props["sheetId"], False

    response = service.spreadsheets().batchUpdate(
        spreadsheetId=SPREADSHEET_ID,
        body={"requests": [{"addSheet": {"properties": {"title": title, "gridProperties": {"frozenRowCount": 1}}}}]},
    ).execute()
    return response["replies"][0]["addSheet"]["properties"]["sheetId"], True


def upload_csv(csv_path):
    rows = read_rows(csv_path)
    title = csv_path.stem
    service = authenticate("sheets", "v4")

    sheet_id, created = get_or_create_sheet(service, title)
    if not created:
        # rerun on the same day: replace the tab contents
        service.spreadsheets().values().clear(spreadsheetId=SPREADSHEET_ID, range=f"'{title}'").execute()

    # RAW so text from emails starting with = or + isn't evaluated as a formula
    service.spreadsheets().values().update(
        spreadsheetId=SPREADSHEET_ID,
        range=f"'{title}'!A1",
        valueInputOption="RAW",
        body={"values": rows},
    ).execute()

    print(f"{len(rows) - 1} rows from {csv_path} written to tab '{title}' "
          f"https://docs.google.com/spreadsheets/d/{SPREADSHEET_ID}/edit#gid={sheet_id}")


if __name__ == "__main__":
    upload_csv(Path(sys.argv[1]) if len(sys.argv) > 1 else latest_notice_csv())
