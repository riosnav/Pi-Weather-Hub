# Copyright 2018 Google LLC
#
# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.

# Sheets API Quickstart example modified to work as a function and to use majorDimension='COLUMNS'
# Source: https://github.com/gsuitedevs/python-samples/blob/master/sheets/quickstart/quickstart.py

from __future__ import print_function
import pickle
import os.path
from googleapiclient.discovery import build
from google_auth_oauthlib.flow import InstalledAppFlow
from google.auth.transport.requests import Request
import googleapiclient
import google_auth_oauthlib
import google

# If modifying these scopes, delete the file token.pickle.
SCOPES = ['https://www.googleapis.com/auth/spreadsheets.readonly']

TOKEN_PATH = './measurements_workers/measurements_resources/token.pickle'
CREDENTIALS_PATH = './measurements_workers/measurements_resources/credentials.json'

# The API client is built once and reused. Building it per request leaked
# an httplib2 connection pool and a discovery cache every time, roughly
# 3.5 MB per call, which exhausted the Pi's memory within a day.
_service = None


def _load_credentials():
    creds = None
    # The file token.pickle stores the user's access and refresh tokens, and is
    # created automatically when the authorization flow completes for the first
    # time.
    if os.path.exists(TOKEN_PATH):
        with open(TOKEN_PATH, 'rb') as token:
            creds = pickle.load(token)
    # If there are no (valid) credentials available, let the user log in.
    if not creds or not creds.valid:
        if creds and creds.expired and creds.refresh_token:
            creds.refresh(Request())
        else:
            flow = InstalledAppFlow.from_client_secrets_file(CREDENTIALS_PATH, SCOPES)
            creds = flow.run_local_server(port=0)
        # Save the credentials for the next run
        with open(TOKEN_PATH, 'wb') as token:
            pickle.dump(creds, token)
    return creds


def close_service():
    """Release the cached API client, if any."""
    global _service
    if _service is not None:
        try:
            _service.close()
        except Exception:
            pass
        finally:
            _service = None


def google_sheets_api_request(spreadsheet_id, range_name):
    global _service
    try:
        if _service is None:
            # google-auth refreshes the access token transparently, so a
            # long-lived client stays valid.
            _service = build('sheets', 'v4', credentials=_load_credentials())

        # Call the Sheets API
        sheet = _service.spreadsheets()
        result = sheet.values().get(spreadsheetId=spreadsheet_id,
                                    range=range_name, majorDimension='COLUMNS').execute()
    except Exception:
        # Drop the client so the next call rebuilds it; a half-broken
        # connection pool would otherwise persist for the process' life.
        close_service()
        raise
    values = result.get('values', [])

    return values