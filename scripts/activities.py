"""Our Activities updater.

Adds new items to data/activities.json and saves photos in assets/activities/.
It only ever ADDS items. Nothing already in the archive is changed or removed.

Sources (each is skipped quietly if its secret is not set):
  * Google Drive folder "Councillor Local Activities"  -> secret GDRIVE_SA_JSON
      Word files (.docx), with pictures inside, or pictures dropped next to them.
  * Facebook pages                                     -> secret FB_PAGE_TOKENS
      JSON like {"Lower Stoke Labour": "<page token>", ...}
  * Optional: ANTHROPIC_API_KEY writes a neat title and a 70-word summary.
      Without it the first 70 words (after the title) are used.
"""
import io, json, os, re, sys, zipfile
from datetime import datetime, timezone, timedelta

import requests
from PIL import Image, ImageOps

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
DATA = os.path.join(ROOT, "data", "activities.json")
IMG_DIR = os.path.join(ROOT, "assets", "activities")
FOLDER_ID = os.environ.get("GDRIVE_FOLDER_ID", "12sE_2Rkz-IzHyWA6hdq8q5u9Ky-LsMRP")
MAX_WORDS = 70
MAX_PHOTOS = 6


def load():
    if os.path.exists(DATA):
        with open(DATA, encoding="utf-8") as f:
            d = json.load(f)
    else:
        d = {}
    d.setdefault("stories", []); d.setdefault("social", []); d.setdefault("usedDriveImages", [])
    return d


def save_photo(raw, name):
    os.makedirs(IMG_DIR, exist_ok=True)
    im = ImageOps.exif_transpose(Image.open(io.BytesIO(raw))).convert("RGB")
    if im.width < 200 or im.height < 200:
        return None  # skip icons / logos
    im.thumbnail((1400, 1400))
    path = os.path.join(IMG_DIR, name + ".jpg")
    im.save(path, quality=80)
    return "assets/activities/" + name + ".jpg"


def trim(text, n=MAX_WORDS):
    words = text.split()
    if len(words) <= n:
        return " ".join(words)
    cut = " ".join(words[:n])
    end = max(cut.rfind(". "), cut.rfind("! "), cut.rfind("? "))
    return cut[: end + 1] if end > len(cut) * 0.5 else cut.rstrip(",;:") + "…"


def ai_summary(text):
    key = os.environ.get("ANTHROPIC_API_KEY")
    if not key:
        return None
    try:
        r = requests.post(
            "https://api.anthropic.com/v1/messages",
            headers={"x-api-key": key, "anthropic-version": "2023-06-01", "content-type": "application/json"},
            json={"model": "claude-haiku-5-5", "max_tokens": 400, "messages": [{"role": "user", "content":
                "This is a councillor's activity report for a ward newsletter website. Ignore any covering email, "
                "phone numbers or email addresses. Reply with JSON only: {\"title\": short title, "
                "\"date\": event date YYYY-MM-DD or null, \"summary\": plain summary of at most 70 words}.\n\n" + text[:15000]}]},
            timeout=60)
        r.raise_for_status()
        out = r.json()["content"][0]["text"]
        out = json.loads(out[out.find("{"): out.rfind("}") + 1])
        out["summary"] = trim(out.get("summary", ""))
        return out
    except Exception as e:
        print("AI summary failed, using plain text:", e)
        return None


def docx_parts(raw):
    """Return (paragraphs, list of image bytes) from a .docx file."""
    z = zipfile.ZipFile(io.BytesIO(raw))
    xml = z.read("word/document.xml").decode("utf8")
    paras = []
    for p in re.findall(r"<w:p[ >].*?</w:p>", xml, flags=re.S):
        t = "".join(re.findall(r"<w:t[^>]*>([^<]*)</w:t>", p))
        t = re.sub(r"\s+", " ", t.replace("&amp;", "&").replace("&quot;", '"').replace("&apos;", "'")).strip()
        if t:
            paras.append(t)
    imgs = [z.read(n) for n in sorted(z.namelist()) if n.startswith("word/media/")
            and n.lower().rsplit(".", 1)[-1] in ("jpg", "jpeg", "png", "gif", "bmp", "webp")]
    # Skip anything before a line of dashes (e.g. a covering email)
    for i, t in enumerate(paras):
        if re.fullmatch(r"[-—_=]{5,}", t.strip()):
            paras = paras[i + 1:]
            break
    return paras, imgs


def plain_text(paras):
    body = [p for p in paras[1:] if not re.search(r"@|\b0\d{9,10}\b", p)]
    long_body = [p for p in body if len(p.split()) >= 15]  # skip headings and short lines
    body = long_body or body
    return paras[0] if paras else "Activity update", trim(" ".join(body))


# ── Google Drive ─────────────────────────────────────────────────────────────
def drive_update(d):
    sa = os.environ.get("GDRIVE_SA_JSON")
    if not sa:
        print("Drive: no GDRIVE_SA_JSON secret, skipping"); return
    from google.oauth2 import service_account
    from googleapiclient.discovery import build
    creds = service_account.Credentials.from_service_account_info(
        json.loads(sa), scopes=["https://www.googleapis.com/auth/drive.readonly"])
    svc = build("drive", "v3", credentials=creds, cache_discovery=False)
    files = svc.files().list(q=f"'{FOLDER_ID}' in parents and trashed=false",
                             fields="files(id,name,mimeType,createdTime)", pageSize=200).execute()["files"]
    known = {s["id"] for s in d["stories"]}
    used = set(d["usedDriveImages"])
    docs = sorted([f for f in files if f["name"].lower().endswith(".docx")], key=lambda f: f["createdTime"])
    loose = [f for f in files if f["mimeType"].startswith("image/") and f["id"] not in used]

    def get(fid):
        return svc.files().get_media(fileId=fid).execute()

    for f in docs:
        sid = "drive-" + f["id"]
        if sid in known:
            continue
        paras, imgs = docx_parts(get(f["id"]))
        created = datetime.fromisoformat(f["createdTime"].replace("Z", "+00:00"))
        # loose pictures uploaded within 2 hours of this Word file belong to it
        for li in loose:
            t = datetime.fromisoformat(li["createdTime"].replace("Z", "+00:00"))
            if abs(t - created) <= timedelta(hours=2) and li["id"] not in used:
                imgs.append(get(li["id"])); used.add(li["id"])
        slug = created.strftime("%Y-%m-%d") + "-" + f["id"][:8]
        photos = []
        for i, raw in enumerate(imgs[:MAX_PHOTOS]):
            try:
                src = save_photo(raw, f"{slug}-{i + 1}")
                if src:
                    photos.append({"src": src, "caption": ""})
            except Exception as e:
                print("Photo skipped:", e)
        ai = ai_summary("\n".join(paras)) or {}
        title, summary = plain_text(paras)
        d["stories"].append({
            "id": sid, "source": "word",
            "title": ai.get("title") or title,
            "date": ai.get("date") or created.strftime("%Y-%m-%d"),
            "added": f["createdTime"],
            "summary": ai.get("summary") or summary,
            "photos": photos})
        print("Drive: added", f["name"])
    d["usedDriveImages"] = sorted(used)


# ── Facebook pages ───────────────────────────────────────────────────────────
def facebook_update(d):
    raw = os.environ.get("FB_PAGE_TOKENS")
    if not raw:
        print("Facebook: no FB_PAGE_TOKENS secret, skipping"); return
    known = {s["id"] for s in d["social"]}
    since = int((datetime.now(timezone.utc) - timedelta(days=14)).timestamp())
    for page, token in json.loads(raw).items():
        try:
            r = requests.get("https://graph.facebook.com/v21.0/me/posts", timeout=30, params={
                "fields": "id,message,created_time,permalink_url,full_picture,attachments{media,subattachments{media}}",
                "since": since, "limit": 50, "access_token": token})
            r.raise_for_status()
        except Exception as e:
            print("Facebook:", page, "failed:", e); continue
        for p in r.json().get("data", []):
            pid = "fb-" + p["id"]
            if pid in known or not (p.get("message") or p.get("full_picture")):
                continue
            urls = []
            for a in (p.get("attachments") or {}).get("data", []):
                for s in (a.get("subattachments") or {}).get("data", []) or [a]:
                    u = ((s.get("media") or {}).get("image") or {}).get("src")
                    if u and u not in urls:
                        urls.append(u)
            if not urls and p.get("full_picture"):
                urls = [p["full_picture"]]
            photos = []
            for i, u in enumerate(urls[:MAX_PHOTOS]):
                try:
                    src = save_photo(requests.get(u, timeout=30).content, f"fb-{p['id'].replace('_', '-')}-{i + 1}")
                    if src:
                        photos.append({"src": src, "caption": ""})
                except Exception as e:
                    print("Photo skipped:", e)
            d["social"].append({
                "id": pid, "source": "facebook", "page": page,
                "date": p["created_time"], "text": trim(p.get("message", "")),
                "link": p.get("permalink_url", ""), "photos": photos})
            print("Facebook: added post from", page)


def main():
    d = load()
    before = json.dumps(d, sort_keys=True)
    for step in (drive_update, facebook_update):
        try:
            step(d)
        except Exception as e:
            print(step.__name__, "failed:", e, file=sys.stderr)
    if json.dumps(d, sort_keys=True) != before:
        d["updated"] = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        with open(DATA, "w", encoding="utf-8") as f:
            json.dump(d, f, indent=2, ensure_ascii=False)
        print("activities.json updated")
    else:
        print("No new activities")


if __name__ == "__main__":
    main()
