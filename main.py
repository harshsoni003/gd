import os
from typing import Optional, List, Dict

from fastapi import FastAPI, Request, HTTPException
from fastapi.responses import RedirectResponse, JSONResponse
from fastapi.middleware.cors import CORSMiddleware
from dotenv import load_dotenv

from googleapiclient.discovery import build
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import Flow
from google.auth.transport.requests import Request as GoogleRequest

from supabase import create_client, Client
import logging

logging.basicConfig(level=logging.INFO)

load_dotenv()

CLIENT_ID = os.getenv("GOOGLE_CLIENT_ID")
CLIENT_SECRET = os.getenv("GOOGLE_CLIENT_SECRET")
REDIRECT_URI = os.getenv("OAUTH_REDIRECT_URI", "http://localhost:8000/auth/callback")
INCLUDE_ALL_DRIVES = os.getenv("INCLUDE_ALL_DRIVES", "false").lower() == "true"

SCOPES = ["https://www.googleapis.com/auth/drive.readonly"]
TOKEN_FILE = "token.json"

SUPABASE_URL = os.getenv("SUPABASE_URL")
SUPABASE_KEY = os.getenv("SUPABASE_KEY")

# Debug environment variables
logging.info(f"SUPABASE_URL loaded: {SUPABASE_URL is not None}")
logging.info(f"SUPABASE_KEY loaded: {SUPABASE_KEY is not None}")
if SUPABASE_URL:
    logging.info(f"SUPABASE_URL: {SUPABASE_URL}")

# Initialize Supabase client with proper typing
supabase: Optional[Client] = None
if SUPABASE_URL and SUPABASE_KEY:
    try:
        supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
        logging.info("✅ Supabase client initialized successfully")
        
        # Test the connection immediately
        test_response = supabase.table("files").select("*").limit(1).execute()
        logging.info("✅ Supabase connection test successful")
        
    except Exception as e:
        logging.error(f"❌ Supabase initialization failed: {str(e)}")
        supabase = None
else:
    logging.warning("❌ Supabase credentials not found in environment variables")
    logging.warning(f"SUPABASE_URL present: {bool(SUPABASE_URL)}")
    logging.warning(f"SUPABASE_KEY present: {bool(SUPABASE_KEY)}")

app = FastAPI(title="Google Drive + FastAPI")

# Configure CORS
app.add_middleware(
    CORSMiddleware,
    allow_origins=["http://localhost:5173"],  # Vite's default port
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

def _new_flow() -> Flow:
    """
    Construct a new OAuth2 Flow (stateless; we don't store flow in memory).
    Using client secret means we don't need PKCE verifier persistence.
    """
    flow = Flow.from_client_config(
        {
            "web": {
                "client_id": CLIENT_ID,
                "client_secret": CLIENT_SECRET,
                "redirect_uris": [REDIRECT_URI],
                "auth_uri": "https://accounts.google.com/o/oauth2/auth",
                "token_uri": "https://oauth2.googleapis.com/token",
            }
        },
        scopes=SCOPES,
    )
    flow.redirect_uri = REDIRECT_URI
    return flow

def _save_credentials(creds: Credentials) -> None:
    """
    Persist credentials so you don't have to log in every time.
    NOTE: This is single-user demo storage; for multi-user apps, use a DB.
    """
    data = {
        "token": creds.token,
        "refresh_token": creds.refresh_token,
        "token_uri": creds.token_uri,
        "client_id": creds.client_id,
        "client_secret": creds.client_secret,
        "scopes": creds.scopes,
    }
    with open(TOKEN_FILE, "w", encoding="utf-8") as f:
        import json
        json.dump(data, f)

def _load_credentials() -> Optional[Credentials]:
    """
    Load and auto-refresh credentials from token.json if present.
    """
    if not os.path.exists(TOKEN_FILE):
        return None

    import json
    with open(TOKEN_FILE, "r", encoding="utf-8") as f:
        info = json.load(f)

    creds = Credentials.from_authorized_user_info(info=info, scopes=SCOPES)

    if creds and creds.expired and creds.refresh_token:
        creds.refresh(GoogleRequest())
        _save_credentials(creds)

    return creds

def get_drive_service() -> Optional[any]:
    creds = _load_credentials()
    if not creds:
        return None
    return build("drive", "v3", credentials=creds)

@app.get("/")
def root():
    """
    If not authenticated, send user to login.
    If authenticated, give quick links.
    """
    if get_drive_service() is None:
        return JSONResponse(
            {"message": "Not authenticated. Visit /login to connect your Google Drive."}
        )
    return JSONResponse(
        {
            "message": "Authenticated. Try /files, /folders, or /logout",
            "endpoints": ["/files", "/folders", "/logout"],
        }
    )

@app.get("/login")
def login():
    """
    Start OAuth flow. Request offline access so we get a refresh_token.
    """
    if not CLIENT_ID or not CLIENT_SECRET:
        raise HTTPException(500, "Missing GOOGLE_CLIENT_ID / GOOGLE_CLIENT_SECRET in .env")

    flow = _new_flow()
    auth_url, _ = flow.authorization_url(
        access_type="offline",
        include_granted_scopes="true",
        prompt="consent"
    )
    return RedirectResponse(auth_url)

@app.get("/auth/callback")
def auth_callback(request: Request):
    """
    Handle Google's redirect, exchange code for tokens, save to token.json.
    """
    code = request.query_params.get("code")
    if not code:
        raise HTTPException(400, "Missing 'code' in callback.")

    try:
        flow = _new_flow()
        flow.fetch_token(code=code)

        creds = flow.credentials
        _save_credentials(creds)

        return RedirectResponse(url="/files")
    except Exception as e:
        raise HTTPException(400, f"OAuth callback error: {str(e)}")

@app.get("/logout")
def logout():
    """
    Delete local token (simple single-user 'logout').
    """
    if os.path.exists(TOKEN_FILE):
        os.remove(TOKEN_FILE)
    return JSONResponse({"message": "Logged out. Tokens deleted. Go to /login to reconnect."})

def _list_all_files_raw(service, q: Optional[str] = None) -> List[Dict]:
    """
    Fetch ALL files matching optional Drive query `q` using pagination.
    """
    items: List[Dict] = []
    page_token = None

    base_kwargs = {
        "pageSize": 1000,
        "fields": "nextPageToken, files(id, name, mimeType, parents, modifiedTime, size, webViewLink, iconLink, owners(displayName, emailAddress), lastModifyingUser(displayName, emailAddress))",
        "q": q,
    }

    if INCLUDE_ALL_DRIVES:
        base_kwargs.update(
            {
                "supportsAllDrives": True,
                "includeItemsFromAllDrives": True,
            }
        )

    while True:
        resp = service.files().list(pageToken=page_token, **base_kwargs).execute()
        items.extend(resp.get("files", []))
        page_token = resp.get("nextPageToken")
        if not page_token:
            break

    return items

@app.get("/files")
def list_files(type: Optional[str] = None, folder_id: Optional[str] = None):
    """
    List files/folders.
    - type: "files" | "folders" | None (all)
    - folder_id: if provided, list only children of that folder
    """
    service = get_drive_service()
    if service is None:
        raise HTTPException(status_code=401, detail="Not authenticated. Visit /login.")

    query_parts = ["trashed=false"]

    if type == "folders":
        query_parts.append("mimeType='application/vnd.google-apps.folder'")
    elif type == "files":
        query_parts.append("mimeType!='application/vnd.google-apps.folder'")

    if folder_id:
        query_parts.append(f"'{folder_id}' in parents")

    q = " and ".join(query_parts) if query_parts else None

    items = _list_all_files_raw(service, q=q)

    # Save only the latest 10 files to Supabase (only if client is initialized)
    if supabase and items:
        logging.info(f"Total items fetched: {len(items)}")
        
        # Sort items by modifiedTime in descending order (latest first)
        sorted_items = sorted(items, key=lambda x: x.get("modifiedTime", ""), reverse=True)
        
        # Take only the latest 10 files
        latest_10_items = sorted_items[:10]
        
        logging.info(f"Saving latest {len(latest_10_items)} files to Supabase")
        
        for i, item in enumerate(latest_10_items):
            try:
                logging.info(f"[{i+1}/10] Processing item: {item['name']}")
                
                # Handle size conversion more safely
                size_value = 0
                if item.get("size"):
                    try:
                        size_value = int(item["size"])
                    except (ValueError, TypeError):
                        size_value = 0
                
                # Extract owner information
                owner_name = ""
                owner_email = ""
                if item.get("owners") and len(item["owners"]) > 0:
                    owner = item["owners"][0]  # Get the first owner
                    owner_name = owner.get("displayName", "")
                    owner_email = owner.get("emailAddress", "")
                
                # Extract last modifying user information
                last_modifier_name = ""
                last_modifier_email = ""
                if item.get("lastModifyingUser"):
                    modifier = item["lastModifyingUser"]
                    last_modifier_name = modifier.get("displayName", "")
                    last_modifier_email = modifier.get("emailAddress", "")
                
                # Prepare data for Supabase with better error handling
                file_data = {
                    "id": item["id"],
                    "name": item["name"],
                    "fileType": item.get("mimeType", "unknown"),
                    "webViewLink": item.get("webViewLink"),
                    "iconLink": item.get("iconLink"),
                    "modifiedTime": item.get("modifiedTime"),
                    "size": size_value,
                    "ownerName": owner_name,
                    "ownerEmail": owner_email,
                    "lastModifierName": last_modifier_name,
                    "lastModifierEmail": last_modifier_email,
                    "rawJson": item  # Store the complete JSON data from Google Drive API
                }
                
                logging.info(f"Attempting to save: {file_data}")
                
                response = supabase.table("files").upsert(file_data).execute()
                
                # Proper error checking
                if hasattr(response, 'error') and response.error:
                    logging.error(f"❌ Supabase error for {item['name']}: {response.error}")
                elif hasattr(response, 'data') and response.data:
                    logging.info(f"✅ Successfully saved {item['name']} to Supabase")
                    logging.debug(f"Response data: {response.data}")
                else:
                    logging.warning(f"⚠️  Unexpected response for {item['name']}: {response}")
                    
            except Exception as e:
                logging.error(f"❌ Error saving {item['name']} to Supabase: {str(e)}")
                logging.error(f"Item data: {item}")
                # Log the full exception for debugging
                import traceback
                logging.error(f"Full traceback: {traceback.format_exc()}")
    else:
        if not supabase:
            logging.warning("Supabase client not available, skipping database save")
        elif not items:
            logging.info("No items to save to Supabase")
        else:
            logging.error("Unknown condition preventing Supabase save")

    # Prepare response items with owner information
    response_items = []
    for item in items:
        # Extract owner information for response
        owner_name = ""
        owner_email = ""
        if item.get("owners") and len(item["owners"]) > 0:
            owner = item["owners"][0]  # Get the first owner
            owner_name = owner.get("displayName", "")
            owner_email = owner.get("emailAddress", "")
        
        # Extract last modifying user information for response
        last_modifier_name = ""
        last_modifier_email = ""
        if item.get("lastModifyingUser"):
            modifier = item["lastModifyingUser"]
            last_modifier_name = modifier.get("displayName", "")
            last_modifier_email = modifier.get("emailAddress", "")
        
        response_items.append({
            "id": item["id"],
            "name": item["name"],
            "fileType": item["mimeType"],
            "webViewLink": item["webViewLink"],
            "iconLink": item["iconLink"],
            "modifiedTime": item["modifiedTime"],
            "size": item.get("size", "N/A"),
            "ownerName": owner_name,
            "ownerEmail": owner_email,
            "lastModifierName": last_modifier_name,
            "lastModifierEmail": last_modifier_email,
            "uploadedBy": last_modifier_name,  # Alias for convenience
            "rawJson": item  # Include the complete JSON data from Google Drive API
        })
    
    return JSONResponse({"count": len(items), "items": response_items})

@app.get("/files/sample-json")
def get_sample_file_json():
    """
    Get a sample of what the raw JSON data looks like for a single file
    """
    service = get_drive_service()
    if service is None:
        raise HTTPException(status_code=401, detail="Not authenticated. Visit /login.")
    
    # Get just one file as a sample
    items = _list_all_files_raw(service, q="trashed=false")
    if not items:
        return JSONResponse({"message": "No files found"})
    
    sample_file = items[0]
    return JSONResponse({
        "message": "Sample raw JSON data from Google Drive API",
        "sample_file_name": sample_file.get("name", "Unknown"),
        "raw_json_structure": sample_file
    })

@app.get("/test-supabase")
def test_supabase_connection():
    """
    Test Supabase connection and table structure
    """
    global supabase
    
    logging.info(f"Testing Supabase connection. Client exists: {supabase is not None}")
    logging.info(f"SUPABASE_URL: {SUPABASE_URL}")
    logging.info(f"SUPABASE_KEY present: {bool(SUPABASE_KEY)}")
    
    # Try to reinitialize if not available
    if not supabase and SUPABASE_URL and SUPABASE_KEY:
        try:
            supabase = create_client(SUPABASE_URL, SUPABASE_KEY)
            logging.info("✅ Supabase client reinitialized in endpoint")
        except Exception as e:
            logging.error(f"❌ Failed to reinitialize Supabase: {str(e)}")
    
    if not supabase:
        return JSONResponse({
            "error": "Supabase client not initialized",
            "debug": {
                "supabase_url_present": bool(SUPABASE_URL),
                "supabase_key_present": bool(SUPABASE_KEY),
                "supabase_url_value": SUPABASE_URL,
                "reinit_attempted": True
            }
        }, status_code=500)
    
    try:
        # Try to fetch existing records from the files table
        logging.info("Attempting to query files table...")
        response = supabase.table("files").select("*").limit(5).execute()
        logging.info(f"Query successful. Data: {response.data}")
        
        return JSONResponse({
            "status": "success",
            "message": "Supabase connection working",
            "existing_records": len(response.data) if response.data else 0,
            "sample_data": response.data[:2] if response.data else [],
            "table_accessible": True
        })
    except Exception as e:
        logging.error(f"Supabase test failed: {str(e)}")
        return JSONResponse({
            "status": "error", 
            "message": f"Supabase connection failed: {str(e)}",
            "table_accessible": False
        }, status_code=500)

@app.get("/folders")
def list_folders(root_only: bool = False):
    """
    Convenience endpoint to list folders.
    - root_only: if True, list only folders in My Drive root.
    """
    service = get_drive_service()
    if service is None:
        raise HTTPException(status_code=401, detail="Not authenticated. Visit /login.")

    if root_only:
        q = "mimeType='application/vnd.google-apps.folder' and 'root' in parents and trashed=false"
    else:
        q = "mimeType='application/vnd.google-apps.folder' and trashed=false"

    items = _list_all_files_raw(service, q=q)
    return JSONResponse({"count": len(items), "items": items})
