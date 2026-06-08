"""
upload_file.py — Google Drive upload with intelligent deduplication.

Handles:
  • OAuth2 authentication (auto-refresh + local server flow)
  • Duplicate detection by exact filename AND by stock_id prefix
  • Pre-check listing (bulk fetch all IDs already in Drive at startup)
  • Resumable uploads for large files

Config via .env:
  GDRIVE_CLIENT_SECRET  — path to OAuth client JSON  (default: client_json.json)
  GDRIVE_TOKEN_FILE     — path to cached token        (default: token.json)
  GDRIVE_FOLDER_ID      — destination folder ID       (required to upload)
"""

from __future__ import annotations

import logging
import mimetypes
import os
import re
from pathlib import Path

from dotenv import load_dotenv
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError
from googleapiclient.http import MediaFileUpload

load_dotenv(os.getenv("ADOBE_ENV_FILE", ".env"), override=True)

log = logging.getLogger("adobe_tool.gdrive")

# Suppress noisy discovery-cache warning from google-api-python-client
logging.getLogger("googleapiclient.discovery_cache").setLevel(logging.ERROR)

_SCOPES = ["https://www.googleapis.com/auth/drive.file"]

_CLIENT_SECRET = os.getenv("GDRIVE_CLIENT_SECRET", "client_json.json")
_TOKEN_FILE    = os.getenv("GDRIVE_TOKEN_FILE",    "token.json")
_FOLDER_ID     = os.getenv("GDRIVE_FOLDER_ID",     "")

# Matches the AS{id}__ prefix written by metadata.py
_STOCK_ID_RE = re.compile(r'^AS(\d{7,12})__', re.IGNORECASE)
# Matches both AS{id}__ and AdobeStock_{id} in any filename
_DRIVE_ID_RE = re.compile(r'(?:^AS|AdobeStock[_-])(\d{7,12})', re.IGNORECASE)


def _get_service():
    creds = None
    if Path(_TOKEN_FILE).exists():
        creds = Credentials.from_authorized_user_file(_TOKEN_FILE, _SCOPES)

    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            if not Path(_CLIENT_SECRET).exists():
                raise FileNotFoundError(
                    f"Google OAuth client secret not found: {_CLIENT_SECRET}\n"
                    "Set GDRIVE_CLIENT_SECRET in .env to the correct path."
                )
            flow = InstalledAppFlow.from_client_secrets_file(_CLIENT_SECRET, _SCOPES)
            creds = flow.run_local_server(port=0)
        Path(_TOKEN_FILE).write_text(creds.to_json())

    return build("drive", "v3", credentials=creds)


def get_drive_stock_ids(folder_id: str = _FOLDER_ID) -> set[str]:
    """
    List every non-trashed file in the Drive folder and return the set of
    Adobe Stock numeric IDs found in their filenames.

    Called once at startup so the download phase can skip images that are
    already in Drive without downloading them at all.
    Returns an empty set (never raises) so a Drive outage never blocks work.
    """
    if not folder_id:
        log.debug("GDRIVE_FOLDER_ID not set — skipping Drive pre-check")
        return set()
    ids: set[str] = set()
    try:
        service = _get_service()
        page_token = None
        while True:
            resp = service.files().list(
                q=f"'{folder_id}' in parents and trashed = false",
                fields="nextPageToken, files(name)",
                pageSize=1000,
                supportsAllDrives=True,
                includeItemsFromAllDrives=True,
                **(dict(pageToken=page_token) if page_token else {}),
            ).execute()
            for f in resp.get("files", []):
                m = _DRIVE_ID_RE.search(f["name"])
                if m:
                    ids.add(m.group(1))
            page_token = resp.get("nextPageToken")
            if not page_token:
                break
        log.info("Drive pre-check: %d stock IDs already in Drive — will skip these", len(ids))
    except Exception as exc:
        log.warning("Drive pre-check failed (%s) — downloads will proceed without Drive guard", exc)
    return ids


def _file_exists_in_drive(service, name: str, folder_id: str) -> str | None:
    """
    Return the webViewLink of the first file with this exact name in the
    given folder, or None if no match is found.

    Uses a single Drive files.list call with a name + parent filter so it
    is fast even in large folders.  Trashed files are excluded.
    """
    try:
        # Drive API requires single-quote escaping in the name value
        safe_name = name.replace("'", "\\'")
        query = (
            f"name = '{safe_name}' "
            f"and '{folder_id}' in parents "
            f"and trashed = false"
        )
        resp = service.files().list(
            q=query,
            fields="files(id, name, webViewLink)",
            pageSize=1,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files = resp.get("files", [])
        if files:
            return files[0].get("webViewLink", "")
    except Exception as exc:
        log.debug("Drive duplicate check failed (%s) — will upload anyway", exc)
    return None


def _file_exists_by_stock_id(service, filename: str, folder_id: str) -> str | None:
    """
    Secondary duplicate check: if the filename carries an AS{id}__ prefix,
    search Drive for any file in the folder whose name contains that prefix.
    This catches the case where the same stock image was previously uploaded
    with a different title/metadata suffix.
    Returns the webViewLink if found, else None.
    """
    m = _STOCK_ID_RE.match(filename)
    if not m:
        return None
    stock_id = m.group(1)
    prefix = f"AS{stock_id}__"
    try:
        safe_prefix = prefix.replace("'", "\\'")
        query = (
            f"name contains '{safe_prefix}' "
            f"and '{folder_id}' in parents "
            f"and trashed = false"
        )
        resp = service.files().list(
            q=query,
            fields="files(id, name, webViewLink)",
            pageSize=1,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files = resp.get("files", [])
        if files:
            log.info("Drive stock-ID match (skipping): %s already uploaded as '%s'",
                     filename, files[0]["name"])
            return files[0].get("webViewLink", "")
    except Exception as exc:
        log.debug("Drive stock-ID check failed (%s) — will proceed with name check", exc)
    return None


def drive_has_stock_id(stock_id: str, folder_id: str = _FOLDER_ID) -> bool:
    """
    Return True if Drive already contains any file for this Adobe Stock ID.

    Searches for both raw Adobe download names (AdobeStock_{id}) and
    metadata-renamed names (AS{id}__) so the check works regardless of
    which stage a previous upload reached.  Returns False on any error so
    a Drive outage never blocks downloads.
    """
    if not stock_id or not folder_id:
        return False
    try:
        service = _get_service()
        raw_prefix  = f"AdobeStock_{stock_id}"
        meta_prefix = f"AS{stock_id}__"
        safe_raw  = raw_prefix.replace("'", "\\'")
        safe_meta = meta_prefix.replace("'", "\\'")
        query = (
            f"(name contains '{safe_raw}' or name contains '{safe_meta}') "
            f"and '{folder_id}' in parents "
            f"and trashed = false"
        )
        resp = service.files().list(
            q=query,
            fields="files(id, name)",
            pageSize=1,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        files = resp.get("files", [])
        if files:
            log.info("Drive check: stock ID %s already in Drive as '%s' — skipping",
                     stock_id, files[0]["name"])
            return True
    except Exception as exc:
        log.debug("Drive stock-ID pre-check failed (%s) — will proceed", exc)
    return False


def upload_to_drive(local_path: Path, folder_id: str = _FOLDER_ID) -> str | None:
    """
    Upload a single file to Google Drive.

    Skips the upload if a file with the same name already exists in the
    destination folder (checked via a Drive API query before uploading).
    Returns the webViewLink on success or if already present, None on failure.
    """
    if not folder_id:
        log.warning("GDRIVE_FOLDER_ID not set — skipping upload for %s", local_path.name)
        return None

    if not local_path.exists():
        log.warning("File not found for upload: %s", local_path)
        return None

    try:
        service = _get_service()

        # ── Duplicate check ───────────────────────────────────────────────
        # Layer 1: exact filename match
        existing_link = _file_exists_in_drive(service, local_path.name, folder_id)
        if existing_link is not None:
            log.info("Already in Drive (skipping): %s", local_path.name)
            return existing_link
        # Layer 2: stock-ID prefix match — catches same image uploaded under a
        # different metadata-derived name (e.g. different AI category/destination)
        existing_link = _file_exists_by_stock_id(service, local_path.name, folder_id)
        if existing_link is not None:
            return existing_link

        mime     = mimetypes.guess_type(str(local_path))[0] or "application/octet-stream"
        metadata = {"name": local_path.name, "parents": [folder_id]}
        media    = MediaFileUpload(str(local_path), mimetype=mime, resumable=True)

        file = service.files().create(
            body=metadata,
            media_body=media,
            fields="id, name, webViewLink",
            supportsAllDrives=True,
        ).execute()

        log.info("Uploaded → Drive: %s  (%s)", file["name"], file.get("webViewLink", ""))
        return file.get("webViewLink")

    except HttpError as exc:
        log.warning("Drive upload failed for %s: %s", local_path.name, exc)
        return None
    except Exception as exc:
        log.warning("Drive upload error for %s: %s", local_path.name, exc)
        return None


def update_drive_file(local_path: Path, folder_id: str = _FOLDER_ID) -> str | None:
    """
    Upload a file to Drive, REPLACING any existing file with the same name.

    Unlike upload_to_drive() which skips if the file exists, this function
    updates the content of the existing file in-place (preserving its Drive ID,
    permissions, and shareable link).  Used for the Excel report which must
    always reflect the latest combined state.

    Returns the webViewLink on success, None on failure.
    """
    if not folder_id:
        log.warning("GDRIVE_FOLDER_ID not set — skipping upload for %s", local_path.name)
        return None

    if not local_path.exists():
        log.warning("File not found for upload: %s", local_path)
        return None

    try:
        service = _get_service()

        # Check if the file already exists in Drive
        safe_name = local_path.name.replace("'", "\\'")
        query = (
            f"name = '{safe_name}' "
            f"and '{folder_id}' in parents "
            f"and trashed = false"
        )
        resp = service.files().list(
            q=query,
            fields="files(id, name, webViewLink)",
            pageSize=1,
            supportsAllDrives=True,
            includeItemsFromAllDrives=True,
        ).execute()
        existing_files = resp.get("files", [])

        mime = mimetypes.guess_type(str(local_path))[0] or "application/octet-stream"
        media = MediaFileUpload(str(local_path), mimetype=mime, resumable=True)

        if existing_files:
            # Update existing file content (preserves ID, link, permissions)
            file_id = existing_files[0]["id"]
            file = service.files().update(
                fileId=file_id,
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            ).execute()
            log.info("Updated in Drive: %s  (%s)", file["name"], file.get("webViewLink", ""))
            return file.get("webViewLink")
        else:
            # First time — create new file
            metadata = {"name": local_path.name, "parents": [folder_id]}
            file = service.files().create(
                body=metadata,
                media_body=media,
                fields="id, name, webViewLink",
                supportsAllDrives=True,
            ).execute()
            log.info("Uploaded → Drive: %s  (%s)", file["name"], file.get("webViewLink", ""))
            return file.get("webViewLink")

    except HttpError as exc:
        log.warning("Drive upload/update failed for %s: %s", local_path.name, exc)
        return None
    except Exception as exc:
        log.warning("Drive upload/update error for %s: %s", local_path.name, exc)
        return None
