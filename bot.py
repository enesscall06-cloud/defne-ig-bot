import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import requests

QUEUE_FILE = Path("content_queue.json")
STATE_FILE = Path("state.json")
MAX_RETRIES = 3

# Meta App Dashboard panelinden güncel Graph API sürümünü kontrol edip
# gerekirse IG_GRAPH_VERSION secret olarak güncelleyebilirsin.
RAW_VERSION = (os.getenv("IG_GRAPH_VERSION") or "v22.0").strip()
GRAPH_VERSION = RAW_VERSION if RAW_VERSION.startswith("v") else f"v{RAW_VERSION}"
BASE_URL = f"https://graph.facebook.com/{GRAPH_VERSION}"

IG_USER_ID = (os.getenv("IG_USER_ID") or "").strip()
IG_ACCESS_TOKEN = (os.getenv("IG_ACCESS_TOKEN") or "").strip()
DEFAULT_LOCATION_ID = (os.getenv("IG_LOCATION_ID") or "").strip()
TG_BOT_TOKEN = (os.getenv("TG_BOT_TOKEN") or "").strip()
TG_CHAT_ID = (os.getenv("TG_CHAT_ID") or "").strip()
DRY_RUN = (os.getenv("DRY_RUN") or "false").strip().lower() == "true"
FORCE_POST_ID = (os.getenv("FORCE_POST_ID") or "").strip()

VALID_TYPES = {"IMAGE", "REELS", "STORY_IMAGE", "STORY_VIDEO", "CAROUSEL"}
VIDEO_EXTS = (".mp4", ".mov", ".m4v")


def load_json(path: Path, default):
    if not path.exists():
        return default
    with path.open("r", encoding="utf-8") as f:
        return json.load(f)


def save_json(path: Path, data) -> None:
    with path.open("w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
        f.write("\n")


def load_state() -> Dict:
    state = load_json(
        STATE_FILE,
        {"published_ids": [], "skipped_ids": [], "failures": {}, "history": []},
    )
    state.setdefault("published_ids", [])
    state.setdefault("skipped_ids", [])
    state.setdefault("failures", {})
    state.setdefault("history", [])
    return state


def send_telegram(message: str) -> None:
    if not TG_BOT_TOKEN or not TG_CHAT_ID:
        return
    try:
        url = f"https://api.telegram.org/bot{TG_BOT_TOKEN}/sendMessage"
        requests.post(
            url,
            json={"chat_id": TG_CHAT_ID, "text": message, "disable_web_page_preview": True},
            timeout=15,
        )
    except Exception as exc:
        print(f"[WARN] Telegram bildirimi gönderilemedi: {exc}")


def parse_iso_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    if dt.tzinfo is None:
        raise ValueError(f"Saat dilimi bilgisi eksik (örn. +03:00 ekle): {value}")
    return dt.astimezone(timezone.utc)


def is_video_url(url: str) -> bool:
    clean_path = url.split("?", 1)[0].lower()
    return clean_path.endswith(VIDEO_EXTS)


def resolve_location_id(item: Dict) -> str:
    # Gönderide açıkça "location_id": "" veya null verilirse konum ekleme.
    if "location_id" in item:
        val = item.get("location_id")
        return str(val).strip() if val is not None else ""
    # Alan yazılmadıysa IG_LOCATION_ID secret varsayılanını kullan.
    return DEFAULT_LOCATION_ID


def validate_location_id(location_id: str, context: str) -> None:
    if location_id and not location_id.isdigit():
        raise ValueError(
            f"Geçersiz location_id ({context}): '{location_id}'. "
            "Facebook Sayfa ID'si sadece rakamlardan oluşmalıdır."
        )


def check_media_url(url: str) -> None:
    if not url or not url.startswith("https://"):
        raise ValueError(f"Geçersiz HTTPS URL: {url}")
    if "KULLANICI_ADIN" in url:
        raise ValueError(f"URL içinde hâlâ 'KULLANICI_ADIN' yer tutucusu var: {url}")

    resp = requests.head(url, allow_redirects=True, timeout=20)
    if resp.status_code == 405:
        with requests.get(url, stream=True, allow_redirects=True, timeout=20) as g_resp:
            if g_resp.status_code != 200:
                raise ValueError(f"Medya URL erişilemiyor ({g_resp.status_code}): {url}")
            ctype = (g_resp.headers.get("Content-Type") or "").lower()
            clen = g_resp.headers.get("Content-Length")
    else:
        if resp.status_code != 200:
            raise ValueError(f"Medya URL erişilemiyor ({resp.status_code}): {url}")
        ctype = (resp.headers.get("Content-Type") or "").lower()
        clen = resp.headers.get("Content-Length")

    allowed = (
        ctype.startswith("image/")
        or ctype.startswith("video/")
        or "application/octet-stream" in ctype
    )
    if not allowed:
        raise ValueError(f"Beklenmeyen Content-Type '{ctype}' -> {url}")

    if clen and clen.isdigit() and int(clen) == 0:
        raise ValueError(f"Dosya boyutu 0 byte görünüyor -> {url}")


def validate_item_media(item: Dict) -> None:
    post_type = item.get("type", "").upper().strip()
    if post_type not in VALID_TYPES:
        raise ValueError(f"Geçersiz içerik tipi '{post_type}'. Geçerliler: {sorted(VALID_TYPES)}")

    if post_type == "CAROUSEL":
        urls = item.get("media_urls") or []
        if not (2 <= len(urls) <= 10):
            raise ValueError(f"CAROUSEL için 2-10 arası media_urls gerekli (bulunan: {len(urls)})")
        for u in urls:
            check_media_url(u)
    else:
        url = (item.get("media_url") or "").strip()
        check_media_url(url)


def api_post(endpoint: str, payload: Dict) -> Dict:
    url = f"{BASE_URL}/{endpoint.lstrip('/')}"
    resp = requests.post(url, data=payload, timeout=45)
    if not resp.ok:
        raise RuntimeError(f"Meta POST hatası [{resp.status_code}] {endpoint}: {resp.text}")
    return resp.json()


def api_get(endpoint: str, params: Dict) -> Dict:
    url = f"{BASE_URL}/{endpoint.lstrip('/')}"
    resp = requests.get(url, params=params, timeout=30)
    if not resp.ok:
        raise RuntimeError(f"Meta GET hatası [{resp.status_code}] {endpoint}: {resp.text}")
    return resp.json()


def create_media_with_location(
    payload: Dict, location_id: str, post_type: str
) -> Tuple[str, bool]:
    data = dict(payload)
    if location_id:
        data["location_id"] = location_id

    try:
        created = api_post(f"{IG_USER_ID}/media", data)
        return str(created["id"]), bool(location_id)
    except RuntimeError as exc:
        err_lower = str(exc).lower()
        if location_id and (post_type == "REELS" or "location" in err_lower):
            print(
                f"[WARN] Meta API '{post_type}' için location_id ({location_id}) kabul etmedi; "
                f"konumsuz tekrar deneniyor. Detay: {exc}"
            )
            data.pop("location_id", None)
            created = api_post(f"{IG_USER_ID}/media", data)
            return str(created["id"]), False
        raise


def wait_for_container(container_id: str, max_attempts: int = 20, delay: int = 15) -> None:
    for attempt in range(1, max_attempts + 1):
        data = api_get(
            container_id,
            {"fields": "status_code,status", "access_token": IG_ACCESS_TOKEN},
        )
        code = (data.get("status_code") or "").upper()
        detail = data.get("status") or ""
        print(f"  [Container {container_id}] Kontrol {attempt}/{max_attempts}: {code} {detail}")

        if code in ("FINISHED", "PUBLISHED"):
            return
        if code in ("ERROR", "EXPIRED"):
            raise RuntimeError(f"Container işleme hatası ({code}): {detail}")

        time.sleep(delay)

    raise RuntimeError(f"Container {container_id} zaman aşımına uğradı ({max_attempts * delay} sn).")


def publish_container(container_id: str) -> Tuple[str, str]:
    res = api_post(
        f"{IG_USER_ID}/media_publish",
        {"creation_id": container_id, "access_token": IG_ACCESS_TOKEN},
    )
    media_id = str(res["id"])
    permalink = ""
    try:
        meta = api_get(media_id, {"fields": "permalink", "access_token": IG_ACCESS_TOKEN})
        permalink = meta.get("permalink") or ""
    except Exception:
        pass
    return media_id, permalink


def publish_item(item: Dict) -> Tuple[str, str, str, str]:
    post_type = item["type"].upper().strip()
    caption = (item.get("caption") or "").strip()
    location_id = resolve_location_id(item)
    item_id = item.get("id", "bilinmiyor")
    validate_location_id(location_id, item_id)

    if post_type == "IMAGE":
        cid, loc_sent = create_media_with_location(
            {
                "image_url": item["media_url"].strip(),
                "caption": caption,
                "access_token": IG_ACCESS_TOKEN,
            },
            location_id,
            post_type,
        )
        wait_for_container(cid, max_attempts=6, delay=5)
        media_id, permalink = publish_container(cid)
        if location_id and loc_sent:
            return media_id, permalink, location_id, f"Konum ID gönderildi: {location_id}"
        if location_id and not loc_sent:
            return (
                media_id,
                permalink,
                "",
                "Konum API tarafından kabul edilmedi, konumsuz paylaşıldı (uygulamadan elle ekleyebilirsin).",
            )
        return media_id, permalink, "", ""

    if post_type == "REELS":
        cid, loc_sent = create_media_with_location(
            {
                "media_type": "REELS",
                "video_url": item["media_url"].strip(),
                "caption": caption,
                "share_to_feed": "true",
                "access_token": IG_ACCESS_TOKEN,
            },
            location_id,
            post_type,
        )
        wait_for_container(cid, max_attempts=20, delay=15)
        media_id, permalink = publish_container(cid)
        if location_id and loc_sent:
            return (
                media_id,
                permalink,
                location_id,
                f"Konum ID gönderildi: {location_id} (Reels'te görünmüyorsa uygulamadan elle ekle).",
            )
        if location_id and not loc_sent:
            return (
                media_id,
                permalink,
                "",
                "Reels'te API konum kabul etmedi, konumsuz paylaşıldı (uygulamadan Ankara ekleyebilirsin).",
            )
        return media_id, permalink, "", ""

    if post_type == "STORY_IMAGE":
        created = api_post(
            f"{IG_USER_ID}/media",
            {
                "media_type": "STORIES",
                "image_url": item["media_url"].strip(),
                "access_token": IG_ACCESS_TOKEN,
            },
        )
        cid = str(created["id"])
        wait_for_container(cid, max_attempts=6, delay=5)
        media_id, permalink = publish_container(cid)
        note = (
            "Story'de API konum etiketi desteklenmez (gerekirse telefondan ekle)."
            if item.get("location_id")
            else ""
        )
        return media_id, permalink, "", note

    if post_type == "STORY_VIDEO":
        created = api_post(
            f"{IG_USER_ID}/media",
            {
                "media_type": "STORIES",
                "video_url": item["media_url"].strip(),
                "access_token": IG_ACCESS_TOKEN,
            },
        )
        cid = str(created["id"])
        wait_for_container(cid, max_attempts=20, delay=15)
        media_id, permalink = publish_container(cid)
        note = (
            "Story'de API konum etiketi desteklenmez (gerekirse telefondan ekle)."
            if item.get("location_id")
            else ""
        )
        return media_id, permalink, "", note

    if post_type == "CAROUSEL":
        child_ids: List[str] = []
        for url in item["media_urls"]:
            u = url.strip()
            if is_video_url(u):
                payload = {
                    "media_type": "VIDEO",
                    "video_url": u,
                    "is_carousel_item": "true",
                    "access_token": IG_ACCESS_TOKEN,
                }
                attempts, delay = 20, 15
            else:
                payload = {
                    "image_url": u,
                    "is_carousel_item": "true",
                    "access_token": IG_ACCESS_TOKEN,
                }
                attempts, delay = 6, 5

            child = api_post(f"{IG_USER_ID}/media", payload)
            child_id = str(child["id"])
            wait_for_container(child_id, max_attempts=attempts, delay=delay)
            child_ids.append(child_id)

        parent_id, loc_sent = create_media_with_location(
            {
                "media_type": "CAROUSEL",
                "children": ",".join(child_ids),
                "caption": caption,
                "access_token": IG_ACCESS_TOKEN,
            },
            location_id,
            post_type,
        )
        wait_for_container(parent_id, max_attempts=10, delay=5)
        media_id, permalink = publish_container(parent_id)
        if location_id and loc_sent:
            return media_id, permalink, location_id, f"Konum ID gönderildi: {location_id}"
        if location_id and not loc_sent:
            return (
                media_id,
                permalink,
                "",
                "Konum API tarafından kabul edilmedi, konumsuz paylaşıldı (uygulamadan elle ekleyebilirsin).",
            )
        return media_id, permalink, "", ""

    raise ValueError(f"Desteklenmeyen tip: {post_type}")


def select_next_item(queue: List[Dict], state: Dict, now_utc: datetime) -> Optional[Dict]:
    published = set(state["published_ids"])
    skipped = set(state["skipped_ids"])

    if FORCE_POST_ID:
        for item in queue:
            if item.get("id") == FORCE_POST_ID:
                if FORCE_POST_ID in published:
                    print(f"[INFO] '{FORCE_POST_ID}' zaten yayınlanmış, tekrar atılmadı.")
                    return None
                return item
        raise ValueError(f"FORCE_POST_ID bulunamadı: {FORCE_POST_ID}")

    due_items: List[Tuple[datetime, Dict]] = []
    for item in queue:
        item_id = item.get("id")
        if not item_id or item_id in published or item_id in skipped:
            continue
        raw_dt = item.get("publish_after")
        if not raw_dt:
            print(f"[WARN] '{item_id}' içinde publish_after eksik, atlanıyor.")
            continue
        try:
            scheduled = parse_iso_utc(raw_dt)
        except Exception as exc:
            print(f"[WARN] '{item_id}' tarih hatası: {exc}")
            continue
        if scheduled <= now_utc:
            due_items.append((scheduled, item))

    if not due_items:
        return None
    due_items.sort(key=lambda pair: pair[0])
    return due_items[0][1]


def verify_ig_credentials() -> None:
    if not IG_USER_ID or not IG_ACCESS_TOKEN:
        raise RuntimeError("IG_USER_ID veya IG_ACCESS_TOKEN eksik (GitHub Secrets kontrol et).")
    info = api_get(
        IG_USER_ID,
        {"fields": "id,username", "access_token": IG_ACCESS_TOKEN},
    )
    print(f"[OK] Meta API bağlantısı doğrulandı: @{info.get('username')} (ID: {info.get('id')})")


def main() -> None:
    now_utc = datetime.now(timezone.utc)
    print(
        f"[START] {now_utc.isoformat()} | Graph={GRAPH_VERSION} | "
        f"DRY_RUN={DRY_RUN} | DEFAULT_LOC={DEFAULT_LOCATION_ID or 'yok'}"
    )

    if not QUEUE_FILE.exists():
        raise FileNotFoundError(f"{QUEUE_FILE} bulunamadı.")

    queue = load_json(QUEUE_FILE, [])
    if not isinstance(queue, list):
        raise ValueError("content_queue.json bir JSON listesi [...] olmalıdır.")

    state = load_state()

    if DRY_RUN:
        print("[DRY_RUN] Tüm kuyruk URL/şema/konum kontrolünden geçiriliyor...")
        validate_location_id(DEFAULT_LOCATION_ID, "IG_LOCATION_ID secret")
        for item in queue:
            iid = item.get("id", "bilinmiyor")
            validate_item_media(item)
            loc_id = resolve_location_id(item)
            validate_location_id(loc_id, iid)
            parse_iso_utc(item["publish_after"])
            print(f"  [OK] {iid} ({item.get('type')}) | location_id={loc_id or 'yok'}")

        if IG_USER_ID and IG_ACCESS_TOKEN:
            verify_ig_credentials()
        else:
            print("[WARN] Secrets henüz eklenmemiş; yalnızca kuyruk/URL testi yapıldı.")

        send_telegram("🧪 [Defne IG Bot] Dry-run testi başarıyla tamamlandı.")
        print("[DRY_RUN] Hata yok, paylaşım yapılmadı.")
        return

    verify_ig_credentials()
    target = select_next_item(queue, state, now_utc)
    if not target:
        print("[INFO] Şu an yayınlanacak zamanı gelmiş içerik yok.")
        return

    item_id = target["id"]
    print(f"[RUN] Seçilen içerik: {item_id} ({target.get('type')})")

    try:
        validate_item_media(target)
        media_id, permalink, applied_loc, location_note = publish_item(target)

        state["published_ids"].append(item_id)
        state["failures"].pop(item_id, None)
        state["history"].append(
            {
                "id": item_id,
                "type": target.get("type"),
                "media_id": media_id,
                "permalink": permalink,
                "location_id": applied_loc,
                "location_note": location_note,
                "published_at": datetime.now(timezone.utc).isoformat(),
            }
        )
        save_json(STATE_FILE, state)

        msg = f"✅ [Defne IG] Yayınlandı: {item_id} ({target.get('type')})\nID: {media_id}"
        if location_note:
            msg += f"\n📍 {location_note}"
        if permalink:
            msg += f"\n{permalink}"
        print(msg)
        send_telegram(msg)

    except Exception as exc:
        count = int(state["failures"].get(item_id, 0)) + 1
        state["failures"][item_id] = count
        if count >= MAX_RETRIES:
            state["skipped_ids"].append(item_id)
            err_msg = (
                f"⛔ [Defne IG] {item_id} {MAX_RETRIES} kez başarısız oldu, kuyruk tıkanmasın diye "
                f"atlandı.\nHata: {exc}"
            )
        else:
            err_msg = f"⚠️ [Defne IG] {item_id} hatası ({count}/{MAX_RETRIES}):\n{exc}"

        save_json(STATE_FILE, state)
        print(err_msg)
        send_telegram(err_msg)
        sys.exit(1)


if __name__ == "__main__":
    main()
