from dataclasses import dataclass
from datetime import datetime

import httplib2
from google.auth.exceptions import GoogleAuthError
from google_auth_httplib2 import AuthorizedHttp
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from work_hours import LUNCH, STAMP, exceeds_shift

METADATA_KEY = "ww"
HEADERS = ["Имя пользователя", "ID Telegram", "Задача", "Дата", "Затраченное время"]
TRANSPORT_ERRORS = (HttpError, GoogleAuthError, httplib2.HttpLib2Error, OSError)


class StorageError(Exception):
    """The storage operation could not be confirmed."""


@dataclass(frozen=True)
class Draft:
    update_id: int
    name: str
    telegram_id: int
    task: str
    stamp: datetime
    duration: str
    seconds: int

    def cells(self):
        return [self.name, str(self.telegram_id), self.task, self.stamp.strftime(STAMP), self.duration]


@dataclass(frozen=True)
class SaveResult:
    review: bool
    duplicate: bool = False


def service_factory(credentials):
    def make():
        http = AuthorizedHttp(credentials, http=httplib2.Http(timeout=8))
        return build("sheets", "v4", http=http, cache_discovery=False)
    return make


class SheetsStore:
    def __init__(self, make_service, spreadsheet_id, tab_id, shift_minutes, tab_name="Sheet1"):
        self.make_service = make_service
        self.spreadsheet_id = spreadsheet_id
        self.tab_id = tab_id
        self.shift_minutes = shift_minutes
        self.tab_name = tab_name

    def verify(self, staging_title=None):
        try:
            with self.make_service() as service:
                api = service.spreadsheets()
                result = api.get(
                    spreadsheetId=self.spreadsheet_id,
                    fields="spreadsheetId,properties(title,timeZone),sheets(properties(sheetId,title))",
                ).execute(num_retries=0)
                if not any(
                    item["properties"]["title"] == self.tab_name and item["properties"]["sheetId"] == self.tab_id
                    for item in result.get("sheets", ())
                ):
                    raise StorageError("Configured tab name and ID do not match")
                if staging_title:
                    properties = result.get("properties", {})
                    if (result.get("spreadsheetId") != self.spreadsheet_id
                            or properties.get("title") != staging_title
                            or properties.get("timeZone") not in {"Europe/Kyiv", "Europe/Kiev"}):
                        raise StorageError("Staging spreadsheet identity or time zone does not match")
                    if self._rows(api, "A1:E1") != [HEADERS]:
                        raise StorageError("Staging spreadsheet headers do not match")
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot verify configured Google Sheets tab") from None

    def _rows(self, api, cells="A2:E"):
        tab = self.tab_name.replace("'", "''")
        return api.values().get(
            spreadsheetId=self.spreadsheet_id, range=f"'{tab}'!{cells}",
            valueRenderOption="FORMATTED_VALUE",
        ).execute(num_retries=0).get("values", [])

    def rows(self):
        try:
            with self.make_service() as service:
                return self._rows(service.spreadsheets())
        except TRANSPORT_ERRORS:
            raise StorageError("Cannot read Google Sheets tab") from None

    def _receipt(self, api, update_id):
        try:
            item = api.developerMetadata().get(
                spreadsheetId=self.spreadsheet_id, metadataId=update_id,
            ).execute(num_retries=0)
        except HttpError as error:
            if error.resp.status == 404:
                return None
            raise
        if (item.get("metadataKey") != METADATA_KEY
                or item.get("metadataValue") not in ("s", "r")
                or item.get("location", {}).get("sheetId") != self.tab_id):
            raise StorageError("Receipt ID is already occupied")
        return SaveResult(review=item["metadataValue"] == "r", duplicate=True)

    def save(self, draft):
        if not 0 < draft.update_id <= 2_147_483_647:
            raise StorageError("Update ID outside Sheets metadata range")
        try:
            with self.make_service() as service:
                api = service.spreadsheets()
                review = draft.task != LUNCH and exceeds_shift(
                    self._rows(api), draft.name, draft.stamp, draft.seconds, self.shift_minutes,
                )
                # Sheets commits both requests together. A repeated metadata ID
                # rejects the batch before a second row can be appended.
                requests = [
                    {"createDeveloperMetadata": {"developerMetadata": {
                        "metadataId": draft.update_id,
                        "metadataKey": METADATA_KEY,
                        "metadataValue": "r" if review else "s",
                        "location": {"sheetId": self.tab_id},
                        "visibility": "DOCUMENT",
                    }}},
                    {"appendCells": {
                        "sheetId": self.tab_id,
                        "rows": [{"values": [
                            {"userEnteredValue": {"stringValue": value}} for value in draft.cells()
                        ]}],
                        "fields": "userEnteredValue",
                    }},
                ]
                try:
                    api.batchUpdate(
                        spreadsheetId=self.spreadsheet_id, body={"requests": requests},
                    ).execute(num_retries=0)
                except TRANSPORT_ERRORS:
                    receipt = self._receipt(api, draft.update_id)
                    if receipt is not None:
                        return receipt
                    raise StorageError("Write confirmation unavailable") from None
                return SaveResult(review)
        except TRANSPORT_ERRORS:
            raise StorageError("Write confirmation unavailable") from None
