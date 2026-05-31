import sqlite3
import os
import re
import base64
import time
import threading
import requests
from functools import wraps
from flask import Flask, render_template, request, redirect, url_for, session, abort
from werkzeug.security import generate_password_hash, check_password_hash
from werkzeug.utils import secure_filename
import json
from datetime import timedelta
from dotenv import load_dotenv

load_dotenv()

app = Flask(__name__)
app.permanent_session_lifetime = timedelta(days=7)
app.config["DATABASE"] = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "database.db"
)
app.config["UPLOAD_FOLDER"] = os.path.join(
    os.path.dirname(os.path.abspath(__file__)), "static", "profile_pics"
)
os.makedirs(app.config["UPLOAD_FOLDER"], exist_ok=True)
app.secret_key = os.environ.get("SECRET_KEY", "fallback-for-dev")
app.config["SESSION_COOKIE_NAME"] = "music_session"
app.config["SESSION_COOKIE_HTTPONLY"] = True
app.config["SESSION_COOKIE_SAMESITE"] = "Lax"
app.config["SESSION_COOKIE_SECURE"] = os.environ.get("SESSION_COOKIE_SECURE", "False").lower() in ("1", "true", "yes")
app.config["SESSION_REFRESH_EACH_REQUEST"] = True

ALLOWED_IMAGE_EXTENSIONS = {"png", "jpg", "jpeg", "gif"}

spotify_token_cache = {"token": None, "expires_at": 0}

def get_spotify_token():
    if spotify_token_cache["token"] and time.time() < spotify_token_cache["expires_at"]:
        return spotify_token_cache["token"]
    
    client_id = os.environ.get("SPOTIFY_CLIENT_ID")
    client_secret = os.environ.get("SPOTIFY_CLIENT_SECRET")
    
    if not client_id or not client_secret:
        return None

    try:
        response = requests.post(
            "https://accounts.spotify.com/api/token",
            headers={
                "Authorization": "Basic " + base64.b64encode(f"{client_id}:{client_secret}".encode()).decode()
            },
            data={"grant_type": "client_credentials"},
            timeout=10
        )
        data = response.json()
        if response.status_code == 200:
            spotify_token_cache["token"] = data.get("access_token")
            spotify_token_cache["expires_at"] = time.time() + data.get("expires_in", 3600) - 60
            return spotify_token_cache["token"]
        return None
    except:
        return None

def get_db():
    db = sqlite3.connect(app.config["DATABASE"])
    db.row_factory = sqlite3.Row
    return db

def close_db(db):
    if db is not None:
        db.close()

GENRE_ARTISTS = {
    "Pop": ["Taylor Swift", "Sabrina Carpenter", "Olivia Rodrigo", "Katy Perry"],
    "Rock": ["Foo Fighters", "The Rolling Stones", "Arctic Monkeys", "Red Hot Chili Peppers"],
    "Hip-Hop": ["Kendrick Lamar", "Drake", "J. Cole", "Travis Scott"],
    "Rap": ["Eminem", "Nicki Minaj", "Kanye West", "Jay-Z"],
    "Jazz": ["Miles Davis", "John Coltrane", "Billie Holiday", "Herbie Hancock"]
}

GENRE_ALBUM_CACHE = {
    "data": None,
    "expires_at": 0
}
GENRE_ALBUM_CACHE_TTL = 300 
GENRE_ALBUM_CACHE_LOCK = threading.Lock()

def normalize_name(text):
    if not text:
        return ""
    return re.sub(r"[^a-z0-9]+", "", text.lower())

def is_variant_title(long_title, short_title):
    long_norm = normalize_name(long_title)
    short_norm = normalize_name(short_title)
    if not long_norm.startswith(short_norm) or long_norm == short_norm:
        return False

    remainder = long_title[len(short_title):].lower()
    if not remainder.strip():
        return False

    if re.search(r"\b(deluxe|expanded|special|anniversary|remaster|reissue|collector|bonus|edition)\b", remainder, re.I):
        return True
    if re.search(r"[\(\[\-:]", remainder):
        return True
    return False

def filter_album_variants(albums):
    filtered = []
    seen_normalized = set()
    for album in albums:
        norm = normalize_name(album["title"])
        if norm in seen_normalized:
            continue
        skip = False
        for kept in list(filtered):
            if is_variant_title(album["title"], kept["title"]):
                skip = True
                break
            if is_variant_title(kept["title"], album["title"]):
                filtered.remove(kept)
                seen_normalized.discard(normalize_name(kept["title"]))
        if not skip:
            filtered.append(album)
            seen_normalized.add(norm)
    return filtered


def spotify_search_albums(query, limit=6, artist_name=None):
    token = get_spotify_token()
    if not token:
        return []

    try:
        response = requests.get(
            "https://api.spotify.com/v1/search",
            params={
                "q": query,
                "type": "album",
                "limit": limit,
                "market": "US"
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=7
        )
        if response.status_code != 200:
            return []
        data = response.json()
        albums = []
        for album in data.get("albums", {}).get("items", []):
            albums.append({
                "spotify_id": album.get("id"),
                "title": album.get("name"),
                "artist": album.get("artists", [{}])[0].get("name", ""),
                "cover_url": album.get("images", [{}])[0].get("url", ""),
                "release_year": album.get("release_date", "")[:4] if album.get("release_date") else ""
            })

        if artist_name:
            desired_artist = normalize_name(artist_name)
            exact_matches = [a for a in albums if normalize_name(a["artist"]) == desired_artist]
            if exact_matches:
                return exact_matches
        return albums
    except Exception:
        return []


def get_genre_albums():
    now = time.time()
    if GENRE_ALBUM_CACHE["data"] is not None and GENRE_ALBUM_CACHE["expires_at"] > now:
        return GENRE_ALBUM_CACHE["data"]

    with GENRE_ALBUM_CACHE_LOCK:
        now = time.time()
        if GENRE_ALBUM_CACHE["data"] is not None and GENRE_ALBUM_CACHE["expires_at"] > now:
            return GENRE_ALBUM_CACHE["data"]

        sections = {}
        per_artist = 4
        max_per_genre = 16
        for genre, artists in GENRE_ARTISTS.items():
            albums = []
            seen = set()
            for artist in artists:
                if len(albums) >= max_per_genre:
                    break
                query = f'artist:"{artist}"'
                artist_albums = spotify_search_albums(query, limit=10, artist_name=artist)
                artist_albums = filter_album_variants(artist_albums)
                count = 0
                for album in artist_albums:
                    if count >= per_artist or len(albums) >= max_per_genre:
                        break
                    if not album["spotify_id"] or album["spotify_id"] in seen:
                        continue
                    seen.add(album["spotify_id"])
                    albums.append(album)
                    count += 1
            if albums:
                sections[genre] = albums

        GENRE_ALBUM_CACHE["data"] = sections
        GENRE_ALBUM_CACHE["expires_at"] = time.time() + GENRE_ALBUM_CACHE_TTL
        return sections

def login_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login"))
        return f(*args, **kwargs)
    return decorated

def admin_required(f):
    @wraps(f)
    def decorated(*args, **kwargs):
        if "username" not in session:
            return redirect(url_for("login"))
        db = get_db()
        user = db.execute("SELECT role FROM users WHERE username = ?", (session["username"],)).fetchone()
        close_db(db)
        if user is None or user["role"] != "admin":
            abort(403)
        return f(*args, **kwargs)
    return decorated

@app.route("/")
def main():
    with open("img.json") as f:
        data = json.load(f)
    return render_template("main.html", images=data["images"])

@app.route("/login", methods=["GET", "POST"])
def login():
    error = None
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        db = get_db()
        user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
        if user is None or not check_password_hash(user["password_hash"], password):
            close_db(db)
            error = "Incorrect username or password"
        else:
            db.execute("UPDATE users SET amount_of_logins = amount_of_logins + 1 WHERE id = ?", (user["id"],))
            db.commit()
            close_db(db)
            session.permanent = True
            session["username"] = user["username"]
            return redirect(url_for("browse"))
    with open("img.json") as f:
        data = json.load(f)
    return render_template("login.html", error=error, images=data["images"])

@app.route("/register", methods=["GET", "POST"])
def register():
    error = None
    if request.method == "POST":
        username = request.form.get("username")
        password = request.form.get("password")
        password_hash = generate_password_hash(password, method="pbkdf2:sha256")
        db = get_db()
        try:
            db.execute("INSERT INTO users(username, password_hash) VALUES(?, ?)", (username, password_hash))
            db.commit()
            session.permanent = True
            session["username"] = username
            return redirect(url_for("browse"))
        except sqlite3.IntegrityError:
            error = "Username already exists"
        finally:
            close_db(db)
    with open("img.json") as f:
        data = json.load(f)
    return render_template("register.html", error=error, images=data["images"])

@app.route("/browse")
def browse():
    query = request.args.get("q", "").strip()
    sort = request.args.get("sort", "newest")
    order = "release_year ASC" if sort == "oldest" else "release_year DESC"
    search_type = request.args.get("type", "album")

    if query:
        db = get_db()
        search_term = f"%{query.lower()}%"
        albums = db.execute(
            f"SELECT * FROM albums WHERE LOWER(title) LIKE ? OR LOWER(artist) LIKE ? ORDER BY {order}",
            (search_term, search_term)
        ).fetchall()
        close_db(db)
        if request.headers.get("X-Requested-With") == "XMLHttpRequest":
            return json.dumps([dict(a) for a in albums])
        return render_template("browse.html", albums=albums, query=query, sort=sort, search_type=search_type, genre_albums=None)

    genre_albums = get_genre_albums()
    if genre_albums:
        return render_template("browse.html", albums=[], query=query, sort=sort, search_type=search_type, genre_albums=genre_albums)

    db = get_db()
    albums = db.execute(f"SELECT * FROM albums ORDER BY {order}").fetchall()
    close_db(db)
    if request.headers.get("X-Requested-With") == "XMLHttpRequest":
        return json.dumps([dict(a) for a in albums])
    return render_template("browse.html", albums=albums, query=query, sort=sort, search_type=search_type, genre_albums=None)

@app.route("/spotify-search")
def spotify_search():
    query = request.args.get("q", "").strip()
    search_type = request.args.get("type", "album")
    offset = request.args.get("offset", 0, type=int)
    limit = 10  
    
    if not query:
        return json.dumps([])

    token = get_spotify_token()
    if not token:
        return json.dumps({"error": "No token"}), 500

    try:
        response = requests.get(
            "https://api.spotify.com/v1/search",
            params={
                "q": query,
                "type": search_type,
                "limit": limit,
                "offset": offset,
                "market": "US"
            },
            headers={"Authorization": f"Bearer {token}"},
            timeout=5
        )
        
        if response.status_code == 200:
            data = response.json()
            results = []
            
            if search_type == "album" and "albums" in data:
                for album in data["albums"]["items"]:
                    results.append({
                        "spotify_id": album["id"],
                        "title": album["name"],
                        "artist": album["artists"][0]["name"] if album["artists"] else "",
                        "cover_url": album["images"][0]["url"] if album["images"] else "",
                        "release_year": album["release_date"][:4] if album.get("release_date") else ""
                    })
                
                return json.dumps({
                    "items": results,
                    "total": data["albums"].get("total", 0),
                    "offset": offset,
                    "limit": limit
                })
            
            elif search_type == "artist" and "artists" in data:
                for artist in data["artists"]["items"]:
                    results.append({
                        "spotify_id": artist["id"],
                        "title": artist["name"],
                        "artist": "Artist",
                        "cover_url": artist["images"][0]["url"] if artist["images"] else "",
                        "is_artist": True
                    })
                
                return json.dumps({
                    "items": results,
                    "total": data["artists"].get("total", 0),
                    "offset": offset,
                    "limit": limit
                })
            
            return json.dumps({"items": [], "total": 0, "offset": offset, "limit": limit})
        
        print(f"Spotify API Error: {response.status_code} - {response.text}")
        return json.dumps({"error": "Search failed"}), response.status_code
        
    except Exception as e:
        print(f"Search error: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"error": str(e)}), 500

@app.route("/artist/<spotify_id>")
def artist_profile(spotify_id):
    token = get_spotify_token()
    if not token:
        abort(500)

    try:
        headers = {"Authorization": f"Bearer {token}"}
        artist_response = requests.get(
            f"https://api.spotify.com/v1/artists/{spotify_id}",
            headers=headers,
            timeout=10
        )
        albums_response = requests.get(
            f"https://api.spotify.com/v1/artists/{spotify_id}/albums",
            headers=headers,
            params={"include_groups": "album,single", "limit": 10, "market": "US"},
            timeout=10
        )

        if artist_response.status_code == 200 and albums_response.status_code == 200:
            artist = artist_response.json()
            albums_data = albums_response.json()
            flat_albums = []
            for album in albums_data.get("items", []):
                flat_albums.append({
                    "spotify_id": album.get("id"),
                    "title": album.get("name"),
                    "artist": album.get("artists", [{}])[0].get("name", ""),
                    "cover_url": album.get("images", [{}])[0].get("url", "") if album.get("images") else "",
                    "release_year": album.get("release_date", "")[:4] if album.get("release_date") else ""
                })
            return render_template(
                "artist.html",
                artist=artist,
                albums=flat_albums,
                total=albums_data.get("total", 0)
            )

        abort(404)
    except Exception as e:
        print(f"Artist profile error: {e}")
        abort(500)

@app.route("/artist/<spotify_id>/albums")
def artist_albums(spotify_id):
    offset = request.args.get("offset", 0, type=int)
    limit = 10
    token = get_spotify_token()
    if not token:
        return json.dumps({"error": "No token"}), 500

    try:
        response = requests.get(
            f"https://api.spotify.com/v1/artists/{spotify_id}/albums",
            headers={"Authorization": f"Bearer {token}"},
            params={"include_groups": "album,single", "limit": limit, "offset": offset, "market": "US"},
            timeout=10
        )

        if response.status_code == 200:
            data = response.json()
            results = []
            for album in data.get("items", []):
                results.append({
                    "spotify_id": album.get("id"),
                    "title": album.get("name"),
                    "artist": album.get("artists", [{}])[0].get("name", ""),
                    "cover_url": album.get("images", [{}])[0].get("url", ""),
                    "release_year": album.get("release_date", "")[:4] if album.get("release_date") else ""
                })
            return json.dumps({
                "items": results,
                "total": data.get("total", 0),
                "offset": offset,
                "limit": limit
            })

        return json.dumps({"error": "Search failed"}), response.status_code
    except Exception as e:
        print(f"Artist albums error: {e}")
        import traceback
        traceback.print_exc()
        return json.dumps({"error": str(e)}), 500

@app.route("/search-album")
def search_album():
    spotify_id, title, artist = request.args.get("spotify_id"), request.args.get("title"), request.args.get("artist")
    cover, year = request.args.get("cover"), request.args.get("year", type=int)
    db = get_db()
    existing = db.execute("SELECT id FROM albums WHERE spotify_id = ?", (spotify_id,)).fetchone()
    if existing:
        close_db(db)
        return redirect(url_for("album", album_id=existing["id"]))
    
    existing_by_title = db.execute("SELECT id FROM albums WHERE title = ? AND artist = ?", (title, artist)).fetchone()
    if existing_by_title:
        close_db(db)
        return redirect(url_for("album", album_id=existing_by_title["id"]))

    db.execute("INSERT INTO albums (title, artist, cover_url, release_year, spotify_id) VALUES (?, ?, ?, ?, ?)", (title, artist, cover, year, spotify_id))
    db.commit()
    new_id = db.execute("SELECT id FROM albums WHERE spotify_id = ?", (spotify_id,)).fetchone()["id"]
    close_db(db)
    return redirect(url_for("album", album_id=new_id))

@app.route("/album/<int:album_id>/review", methods=["POST"])
@login_required
def album_review(album_id):
    rating = request.form.get("rating", type=int)
    comment = request.form.get("comment", "").strip()
    if rating not in (1, 2, 3, 4, 5):
        abort(400)

    db = get_db()
    user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    if not user:
        close_db(db)
        abort(403)

    existing = db.execute("SELECT id FROM reviews WHERE user_id = ? AND album_id = ?", (user["id"], album_id)).fetchone()
    if existing:
        db.execute("UPDATE reviews SET rating = ?, comment = ?, created_at = datetime('now') WHERE id = ?", (rating, comment, existing["id"]))
    else:
        try:
            db.execute("INSERT INTO reviews (user_id, album_id, rating, comment) VALUES (?, ?, ?, ?)", (user["id"], album_id, rating, comment))
        except sqlite3.IntegrityError:
            db.execute(
                "UPDATE reviews SET rating = ?, comment = ?, created_at = datetime('now') WHERE user_id = ? AND album_id = ?",
                (rating, comment, user["id"], album_id),
            )

    db.execute(
        "UPDATE albums SET avg_rating = (SELECT ROUND(AVG(rating), 2) FROM reviews WHERE album_id = ?) WHERE id = ?",
        (album_id, album_id),
    )
    db.commit()
    close_db(db)
    return redirect(url_for("album", album_id=album_id))

@app.route("/album/<int:album_id>/review/delete", methods=["POST"])
@login_required
def delete_album_review(album_id):
    db = get_db()
    user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    if not user:
        close_db(db)
        abort(403)

    db.execute("DELETE FROM reviews WHERE album_id = ? AND user_id = ?", (album_id, user["id"]))
    db.execute(
        "UPDATE albums SET avg_rating = COALESCE((SELECT ROUND(AVG(rating), 2) FROM reviews WHERE album_id = ?), 0) WHERE id = ?",
        (album_id, album_id)
    )
    db.commit()
    close_db(db)
    return redirect(url_for("album", album_id=album_id))

@app.route("/album/<int:album_id>/favorite", methods=["POST"])
@login_required
def album_favorite(album_id):
    db = get_db()
    user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    if not user:
        close_db(db)
        abort(403)

    existing = db.execute("SELECT id FROM favorites WHERE user_id = ? AND album_id = ?", (user["id"], album_id)).fetchone()
    if existing:
        db.execute("DELETE FROM favorites WHERE id = ?", (existing["id"],))
    else:
        db.execute("INSERT INTO favorites (user_id, album_id) VALUES (?, ?)", (user["id"], album_id))

    db.execute(
        "UPDATE albums SET favorites_count = (SELECT COUNT(*) FROM favorites WHERE album_id = ?) WHERE id = ?",
        (album_id, album_id)
    )
    db.commit()
    close_db(db)
    return redirect(url_for("album", album_id=album_id))

@app.route("/album/<int:album_id>")
def album(album_id):
    db = get_db()
    album = db.execute("SELECT * FROM albums WHERE id = ?", (album_id,)).fetchone()
    if album is None:
        close_db(db)
        abort(404)

    reviews = db.execute(
        "SELECT reviews.*, users.username FROM reviews JOIN users ON reviews.user_id = users.id WHERE reviews.album_id = ? ORDER BY reviews.created_at DESC",
        (album_id,),
    ).fetchall()

    user_review = None
    is_favorite = False
    if "username" in session:
        user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
        if user:
            user_review = db.execute(
                "SELECT * FROM reviews WHERE album_id = ? AND user_id = ?",
                (album_id, user["id"]),
            ).fetchone()
            is_favorite = bool(db.execute(
                "SELECT id FROM favorites WHERE album_id = ? AND user_id = ?",
                (album_id, user["id"]),
            ).fetchone())

    close_db(db)
    return render_template("album.html", album=album, reviews=reviews, user_review=user_review, is_favorite=is_favorite)

@app.route("/admin")
@admin_required
def admin():
    db = get_db()
    current_user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    users = db.execute(
        """
        SELECT u.*,
               COALESCE((SELECT COUNT(*) FROM reviews r WHERE r.user_id = u.id), 0) AS review_count,
               COALESCE((SELECT COUNT(*) FROM favorites f WHERE f.user_id = u.id), 0) AS favorites_count
        FROM users u
        ORDER BY u.created_at DESC
        """
    ).fetchall()
    close_db(db)
    return render_template("admin.html", users=users, current_user_id=current_user["id"])

@app.route("/admin/user/<int:user_id>/delete", methods=["POST"])
@admin_required
def admin_delete_user(user_id):
    db = get_db()
    target_user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target_user:
        close_db(db)
        abort(404)
    if target_user["username"] == session["username"]:
        close_db(db)
        abort(403)

    review_album_ids = [row[0] for row in db.execute("SELECT DISTINCT album_id FROM reviews WHERE user_id = ?", (user_id,)).fetchall()]
    favorite_album_ids = [row[0] for row in db.execute("SELECT DISTINCT album_id FROM favorites WHERE user_id = ?", (user_id,)).fetchall()]

    db.execute("DELETE FROM reviews WHERE user_id = ?", (user_id,))
    db.execute("DELETE FROM favorites WHERE user_id = ?", (user_id,))
    db.execute("DELETE FROM follows WHERE follower_id = ? OR following_id = ?", (user_id, user_id))
    db.execute("DELETE FROM users WHERE id = ?", (user_id,))

    for album_id in set(review_album_ids + favorite_album_ids):
        db.execute(
            "UPDATE albums SET avg_rating = COALESCE((SELECT ROUND(AVG(rating), 2) FROM reviews WHERE album_id = ?), 0), favorites_count = (SELECT COUNT(*) FROM favorites WHERE album_id = ?) WHERE id = ?",
            (album_id, album_id, album_id),
        )

    db.commit()
    close_db(db)
    return redirect(url_for("admin"))

@app.route("/admin/user/<int:user_id>/toggle_role", methods=["POST"])
@admin_required
def admin_toggle_user_role(user_id):
    db = get_db()
    target_user = db.execute("SELECT id, role, username FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target_user:
        close_db(db)
        abort(404)

    if target_user["username"] == session["username"] and target_user["role"] == "admin":
        close_db(db)
        abort(403)

    new_role = "user" if target_user["role"] == "admin" else "admin"
    db.execute("UPDATE users SET role = ? WHERE id = ?", (new_role, user_id))
    db.commit()
    close_db(db)
    return redirect(url_for("admin"))

@app.route("/admin/user/<int:user_id>/edit", methods=["GET", "POST"])
@admin_required
def admin_edit_user(user_id):
    db = get_db()
    target_user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target_user:
        close_db(db)
        abort(404)

    error = None
    if request.method == "POST":
        username = request.form.get("username", "").strip()
        bio = request.form.get("bio", "").strip()
        profile_pic_url = request.form.get("profile_pic_url", "").strip()
        profile_pic_file = request.files.get("profile_pic_file")

        if not username:
            error = "Username is required"
        else:
            if profile_pic_file and profile_pic_file.filename:
                filename = secure_filename(profile_pic_file.filename)
                ext = filename.rsplit(".", 1)[-1].lower()
                if ext in ALLOWED_IMAGE_EXTENSIONS:
                    saved_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
                    profile_pic_file.save(saved_path)
                    profile_pic_url = url_for("static", filename=f"profile_pics/{filename}")
                else:
                    error = "Allowed image types: png, jpg, jpeg, gif"

        if not error:
            try:
                db.execute(
                    "UPDATE users SET username = ?, bio = ?, profile_pic = ? WHERE id = ?",
                    (username, bio, profile_pic_url or target_user["profile_pic"], user_id),
                )
                db.commit()
                close_db(db)
                return redirect(url_for("admin"))
            except sqlite3.IntegrityError:
                error = "Username already exists"

    close_db(db)
    return render_template("admin_edit_user.html", user=target_user, error=error)

@app.route("/admin/user/<int:user_id>/clear_data", methods=["POST"])
@admin_required
def admin_clear_user_data(user_id):
    db = get_db()
    target_user = db.execute("SELECT * FROM users WHERE id = ?", (user_id,)).fetchone()
    if not target_user:
        close_db(db)
        abort(404)

    review_album_ids = [row[0] for row in db.execute("SELECT DISTINCT album_id FROM reviews WHERE user_id = ?", (user_id,)).fetchall()]
    favorite_album_ids = [row[0] for row in db.execute("SELECT DISTINCT album_id FROM favorites WHERE user_id = ?", (user_id,)).fetchall()]
    db.execute("DELETE FROM reviews WHERE user_id = ?", (user_id,))
    db.execute("DELETE FROM favorites WHERE user_id = ?", (user_id,))
    db.execute("DELETE FROM follows WHERE follower_id = ? OR following_id = ?", (user_id, user_id))

    for album_id in set(review_album_ids + favorite_album_ids):
        db.execute(
            "UPDATE albums SET avg_rating = COALESCE((SELECT ROUND(AVG(rating), 2) FROM reviews WHERE album_id = ?), 0), favorites_count = (SELECT COUNT(*) FROM favorites WHERE album_id = ?) WHERE id = ?",
            (album_id, album_id, album_id),
        )

    db.commit()
    close_db(db)
    return redirect(url_for("admin"))

@app.route("/logout", methods=["POST"])
@login_required
def logout():
    session.clear()
    return redirect(url_for("login"))


@app.route("/account", methods=["GET", "POST"])
@login_required
def account():
    error = None
    search_query = request.args.get("search", "").strip()
    if request.method == "POST":
        profile_pic_url = request.form.get("profile_pic_url", "").strip()
        profile_pic_file = request.files.get("profile_pic_file")
        if profile_pic_file and profile_pic_file.filename:
            filename = secure_filename(profile_pic_file.filename)
            ext = filename.rsplit(".", 1)[-1].lower()
            if ext in ALLOWED_IMAGE_EXTENSIONS:
                saved_path = os.path.join(app.config["UPLOAD_FOLDER"], filename)
                profile_pic_file.save(saved_path)
                profile_pic_url = url_for("static", filename=f"profile_pics/{filename}")
            else:
                error = "Allowed image types: png, jpg, jpeg, gif"
        if profile_pic_url and not error:
            db = get_db()
            db.execute("UPDATE users SET profile_pic = ? WHERE username = ?", (profile_pic_url, session["username"]))
            db.commit()
            close_db(db)
            return redirect(url_for("account"))

    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username = ?", (session["username"],)).fetchone()
    favorites = db.execute(
        "SELECT albums.* FROM albums JOIN favorites ON favorites.album_id = albums.id JOIN users ON users.id = favorites.user_id WHERE users.username = ? ORDER BY favorites.created_at DESC",
        (session["username"],),
    ).fetchall()
    review_count = db.execute(
        "SELECT COUNT(*) AS count FROM reviews WHERE user_id = (SELECT id FROM users WHERE username = ?)",
        (session["username"],),
    ).fetchone()["count"]
    followers_count = db.execute(
        "SELECT COUNT(*) AS count FROM follows WHERE following_id = (SELECT id FROM users WHERE username = ?)",
        (session["username"],),
    ).fetchone()["count"]
    following_count = db.execute(
        "SELECT COUNT(*) AS count FROM follows WHERE follower_id = (SELECT id FROM users WHERE username = ?)",
        (session["username"],),
    ).fetchone()["count"]
    search_results = []
    if search_query:
        search_results = db.execute(
            "SELECT username, profile_pic, bio FROM users WHERE (LOWER(username) LIKE ? OR LOWER(bio) LIKE ?) AND username != ? ORDER BY username LIMIT 20",
            (f"%{search_query.lower()}%", f"%{search_query.lower()}%", session["username"]),
        ).fetchall()
    close_db(db)
    return render_template(
        "profile.html",
        user=user,
        favorites=favorites,
        review_count=review_count,
        followers_count=followers_count,
        following_count=following_count,
        is_own_profile=True,
        is_following=False,
        search_query=search_query,
        search_results=search_results,
        error=error,
    )

@app.route("/follow/<username>", methods=["POST"])
@login_required
def follow_user(username):
    if username == session["username"]:
        return redirect(url_for("account"))

    db = get_db()
    follower = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    target = db.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
    if not target:
        close_db(db)
        abort(404)

    existing = db.execute(
        "SELECT id FROM follows WHERE follower_id = ? AND following_id = ?",
        (follower["id"], target["id"]),
    ).fetchone()
    if existing:
        db.execute("DELETE FROM follows WHERE id = ?", (existing["id"],))
    else:
        db.execute(
            "INSERT OR IGNORE INTO follows (follower_id, following_id) VALUES (?, ?)",
            (follower["id"], target["id"]),
        )
    db.commit()
    close_db(db)
    return redirect(url_for("profile", username=username))

@app.route("/profile/<username>")
@login_required
def profile(username):
    search_query = request.args.get("search", "").strip()
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not user:
        close_db(db)
        abort(404)

    profile_user_id = user["id"]
    current_user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    favorites = db.execute(
        "SELECT albums.* FROM albums JOIN favorites ON favorites.album_id = albums.id WHERE favorites.user_id = ? ORDER BY favorites.created_at DESC",
        (profile_user_id,),
    ).fetchall()
    review_count = db.execute(
        "SELECT COUNT(*) AS count FROM reviews WHERE user_id = ?",
        (profile_user_id,),
    ).fetchone()["count"]
    followers_count = db.execute(
        "SELECT COUNT(*) AS count FROM follows WHERE following_id = ?",
        (profile_user_id,),
    ).fetchone()["count"]
    following_count = db.execute(
        "SELECT COUNT(*) AS count FROM follows WHERE follower_id = ?",
        (profile_user_id,),
    ).fetchone()["count"]
    is_own_profile = session["username"] == username
    is_following = False
    if current_user and not is_own_profile:
        is_following = bool(
            db.execute(
                "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?",
                (current_user["id"], profile_user_id),
            ).fetchone()
        )

    search_results = []
    if search_query:
        search_results = db.execute(
            "SELECT username, profile_pic, bio FROM users WHERE (LOWER(username) LIKE ? OR LOWER(bio) LIKE ?) AND username != ? ORDER BY username LIMIT 20",
            (f"%{search_query.lower()}%", f"%{search_query.lower()}%", session["username"]),
        ).fetchall()
    close_db(db)
    return render_template(
        "profile.html",
        user=user,
        favorites=favorites,
        review_count=review_count,
        followers_count=followers_count,
        following_count=following_count,
        is_own_profile=is_own_profile,
        is_following=is_following,
        search_query=search_query,
        search_results=search_results,
        error=None,
    )

@app.route("/followers/<username>")
@login_required
def followers(username):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not user:
        close_db(db)
        abort(404)

    followers_list = db.execute(
        "SELECT users.id, users.username, users.profile_pic, users.bio FROM users JOIN follows ON users.id = follows.follower_id WHERE follows.following_id = ? ORDER BY users.username",
        (user["id"],),
    ).fetchall()

    current_user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    
    followers_with_status = []
    for follower in followers_list:
        is_following = False
        if current_user:
            is_following = bool(
                db.execute(
                    "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?",
                    (current_user["id"], follower["id"]),
                ).fetchone()
            )
        followers_with_status.append({
            "id": follower["id"],
            "username": follower["username"],
            "profile_pic": follower["profile_pic"],
            "bio": follower["bio"],
            "is_following": is_following,
        })

    close_db(db)
    return render_template(
        "followers.html",
        user=user,
        followers=followers_with_status,
    )


@app.route("/following/<username>")
@login_required
def following(username):
    db = get_db()
    user = db.execute("SELECT * FROM users WHERE username = ?", (username,)).fetchone()
    if not user:
        close_db(db)
        abort(404)

    following_list = db.execute(
        "SELECT users.id, users.username, users.profile_pic, users.bio FROM users JOIN follows ON users.id = follows.following_id WHERE follows.follower_id = ? ORDER BY users.username",
        (user["id"],),
    ).fetchall()

    current_user = db.execute("SELECT id FROM users WHERE username = ?", (session["username"],)).fetchone()
    
    following_with_status = []
    for follow in following_list:
        is_following = False
        if current_user:
            is_following = bool(
                db.execute(
                    "SELECT 1 FROM follows WHERE follower_id = ? AND following_id = ?",
                    (current_user["id"], follow["id"]),
                ).fetchone()
            )
        following_with_status.append({
            "id": follow["id"],
            "username": follow["username"],
            "profile_pic": follow["profile_pic"],
            "bio": follow["bio"],
            "is_following": is_following,
        })

    close_db(db)
    return render_template(
        "following.html",
        user=user,
        following=following_with_status,
    )


@app.route("/library")
@login_required
def library():
    db = get_db()
    reviews = db.execute(
        "SELECT reviews.*, albums.title, albums.artist, albums.cover_url FROM reviews JOIN albums ON reviews.album_id = albums.id JOIN users ON reviews.user_id = users.id WHERE users.username = ? ORDER BY reviews.created_at DESC",
        (session["username"],),
    ).fetchall()
    close_db(db)
    return render_template("library.html", reviews=reviews)


if __name__ == "__main__":
    app.run(debug=True)