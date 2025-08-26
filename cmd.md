pip install -r requirements.txt
python -m venv venv
venv\Scripts\activate

Run it
uvicorn main:app --reload


Flow:

Open http://localhost:8000/ → message says go to /login.

Visit http://localhost:8000/login → Google OAuth → consent.

You’re redirected to /files → see JSON with all Drive items.

Try:

http://localhost:8000/files?type=folders

http://localhost:8000/files?type=files

http://localhost:8000/folders?root_only=true

http://localhost:8000/files?folder_id=YOUR_FOLDER_ID