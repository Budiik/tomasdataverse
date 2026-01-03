from fastapi import FastAPI, Request
from fastapi.responses import PlainTextResponse
import sqlite3, os, requests

DB = os.getenv("DB_PATH","./dv_sync.db")
DV = os.getenv("DV_BASE","http://localhost:8080")
API_BASE = os.getenv("API_BASE", "http://localhost:8000")
API_TOKEN = os.getenv("API_TOKEN", "")
CATALOG_ID = os.getenv("CATALOG_ID", "")

app = FastAPI()
conn = sqlite3.connect(DB, check_same_thread=False)
conn.execute("create table if not exists dv_links(dataset_id integer primary key, global_id text, landing_url text)")
conn.commit()

def extract_field(fields, type_name, default=None):
    """Extract a field value from Dataverse metadata fields."""
    for field in fields:
        if field.get("typeName") == type_name:
            return field.get("value", default)
    return default

def extract_compound_fields(fields, type_name):
    """Extract multiple compound fields from Dataverse metadata."""
    for field in fields:
        if field.get("typeName") == type_name:
            return field.get("value", [])
    return []

def split_name(name):
    """Split a full name into name and surname. Simple implementation."""
    parts = name.strip().split()
    if len(parts) == 1:
        return {"name": parts[0], "surname": ""}
    elif len(parts) == 2:
        return {"name": parts[0], "surname": parts[1]}
    else:
        # Assume last word is surname, rest is name
        return {"name": " ".join(parts[:-1]), "surname": parts[-1]}

def build_acquisition_payload(dataset_json):
    """Build the acquisition request payload from Dataverse dataset JSON."""
    version = dataset_json.get("latestVersion", {})
    metadata_blocks = version.get("metadataBlocks", {})
    citation_fields = metadata_blocks.get("citation", {}).get("fields", [])
    
    # Extract basic fields
    title = extract_field(citation_fields, "title", "")
    
    # Extract description/summary
    ds_descriptions = extract_compound_fields(citation_fields, "dsDescription")
    summary = ""
    content = ""
    if ds_descriptions:
        first_desc_obj = ds_descriptions[0]
        if isinstance(first_desc_obj, dict):
            ds_desc_value = first_desc_obj.get("dsDescriptionValue", {})
            if isinstance(ds_desc_value, dict):
                first_desc = ds_desc_value.get("value", "")
            else:
                first_desc = str(ds_desc_value)
        else:
            first_desc = str(first_desc_obj)
        if first_desc:
            summary = first_desc
            content = first_desc  # Use same for both, or could concatenate all
    
    # Extract authors
    author_fields = extract_compound_fields(citation_fields, "author")
    authors = []
    for author_field in author_fields:
        if isinstance(author_field, dict):
            author_name_obj = author_field.get("authorName", {})
            if isinstance(author_name_obj, dict):
                full_name = author_name_obj.get("value", "")
            else:
                full_name = str(author_name_obj) if author_name_obj else ""
            if full_name:
                author_dict = split_name(full_name)
                # Only add if we have both name and surname (as required by the endpoint)
                if author_dict.get("name") and author_dict.get("surname"):
                    authors.append(author_dict)
    
    # Extract categories/subjects
    subjects = extract_field(citation_fields, "subject", [])
    categories = []
    for subject in subjects:
        if subject:
            categories.append({
                "term": subject,
                "label": subject,
                "scheme": "discipline"
            })
    
    # Extract publisher
    publisher = dataset_json.get("publisher", "")
    
    # Extract publication date
    published_at = dataset_json.get("publicationDate", "") or version.get("publicationDate", "")
    
    # Extract citation
    citation = version.get("citation", "")
    
    # Extract file information
    files = version.get("files", [])
    mime = "application/octet-stream"  # default
    dataverse_url = ""
    if files and len(files) > 0:
        first_file = files[0]
        if isinstance(first_file, dict):
            # Try different possible structures for file data
            data_file = first_file.get("dataFile", {})
            if isinstance(data_file, dict):
                mime = data_file.get("contentType") or first_file.get("contentType") or mime
                file_id = data_file.get("id")
                if file_id:
                    dataverse_url = f"{DV}/api/access/datafile/{file_id}"
            else:
                # Fallback: file might be the dataFile directly
                mime = first_file.get("contentType", mime)
                file_id = first_file.get("id")
                if file_id:
                    dataverse_url = f"{DV}/api/access/datafile/{file_id}"
    
    # Build payload
    payload = {
        "catalog_id": CATALOG_ID,
        "title": title,
        "mime": mime,
        "dataverse_url": dataverse_url,
    }
    
    # Add optional fields if they exist
    if summary:
        payload["summary"] = summary
    if content:
        payload["content"] = content
    if publisher:
        payload["publisher"] = publisher
    if published_at:
        payload["published_at"] = published_at
    if citation:
        payload["citation"] = citation
    if authors:
        payload["authors"] = authors
    if categories:
        payload["categories"] = categories
    
    # Add identifiers if available
    persistent_id = version.get("datasetPersistentId", "")
    if persistent_id:
        identifiers = {"dataverse_id": persistent_id}
        persistent_url = dataset_json.get("persistentUrl", "")
        if persistent_url:
            identifiers["url"] = persistent_url
        payload["identifiers"] = identifiers
    
    return payload

@app.post("/dataverse-sync")
async def sync(req: Request):
    data = await req.json()
    dsid = int(data["dataset_id"])
    dataset_response = requests.get(f"{DV}/api/datasets/{dsid}", timeout=30)
    dataset_response.raise_for_status()
    dataset_json = dataset_response.json()["data"]
    
    # Store in SQLite (keeping existing behavior)
    version = dataset_json.get("latestVersion", {})
    pid = version.get("datasetPersistentId", "")
    landing = dataset_json.get("persistentUrl", "")
    conn.execute("insert or replace into dv_links(dataset_id, global_id, landing_url) values(?,?,?)", (dsid, pid, landing))
    conn.commit()
    
    # Build and send acquisition request
    if CATALOG_ID and API_BASE:
        payload = build_acquisition_payload(dataset_json)
        headers = {
            "Content-Type": "application/json",
        }
        if API_TOKEN:
            headers["Authorization"] = f"Bearer {API_TOKEN}"
        
        try:
            acq_response = requests.post(
                f"{API_BASE}/api/v1/dataverse/acquisitions",
                headers=headers,
                json=payload,
                timeout=30
            )
            acq_response.raise_for_status()
            return PlainTextResponse(f"OK - Acquisition created: {acq_response.status_code}")
        except requests.exceptions.RequestException as e:
            # Log error but don't fail the webhook
            error_msg = str(e)
            if hasattr(e, 'response') and e.response is not None:
                error_msg = f"{error_msg} - Response: {e.response.text}"
            return PlainTextResponse(f"OK - Dataset synced, but acquisition failed: {error_msg}", status_code=200)
    
    return PlainTextResponse("OK")
