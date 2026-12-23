import asyncio
import time
import requests
import logging
import re
import os
from dotenv import load_dotenv
from pyrogram import Client, errors, filters

from bot.database import Database

# Load environment variables
load_dotenv()

logging.basicConfig(
    format="%(asctime)s %(levelname)s %(name)s %(message)s",
    level=logging.INFO,
)
log = logging.getLogger("checker")

API_ID = int(os.getenv("API_ID", "0"))
API_HASH = os.getenv("API_HASH", "")
BOT_TOKEN = os.getenv("BOT_TOKEN", "")

if not API_ID or not API_HASH:
    raise ValueError("API_ID atau API_HASH tidak ditemukan di .env")

# Initialize Pyrogram Client
app = Client("checker", api_id=API_ID, api_hash=API_HASH)

BACKUP_CH_ID = os.getenv("BACKUP_CH_ID", "")
BACKUP_CH_ID = int(BACKUP_CH_ID) if BACKUP_CH_ID.strip() else 0
KEEP_CH_ID = os.getenv("KEEP_CH_ID", "")
KEEP_CH_ID = int(KEEP_CH_ID) if KEEP_CH_ID.strip() else 0
POST_CH_ID = os.getenv("POST_CH_ID", "")
POST_CH_ID = int(POST_CH_ID) if POST_CH_ID.strip() else 0

if BACKUP_CH_ID:
    @app.on_message(filters.chat(BACKUP_CH_ID))
    async def on_code_claimed_notification(client, message):
        text = message.text or message.caption or ""
        if "Kode Akses Digunakan" in text and "Kode:" in text:
            match = re.search(r"Kode:\s*(\S+)", text)
            if match:
                code = match.group(1)
                log.info(f"Detected code claimed: {code}")
                # Cari post manual untuk menandai telah diklaim
                async for m in client.search_messages(BACKUP_CH_ID, query=code):
                    if m.id != message.id:
                        msg_text = m.text.markdown if m.text else (m.caption.markdown if m.caption else "")
                        if msg_text and code in msg_text:
                            if "telah diklaim" not in msg_text.split(code, 1)[-1][:20]:
                                new_text = re.sub(rf"({re.escape(code)})(?!\s*\(telah diklaim\))", r"\1 (telah diklaim)", msg_text)
                                if new_text != msg_text:
                                    try:
                                        if m.text:
                                            await m.edit_text(new_text)
                                        else:
                                            await m.edit_caption(new_text)
                                        log.info(f"Marked code {code} as claimed in message {m.id}")
                                    except Exception as e:
                                        log.error(f"Failed to edit message {m.id}: {e}")

def _parse_from_chat(raw: str):
    val = (raw or "").strip()
    if val.startswith("-") and val[1:].isdigit():
        return int(val)
    if val.isdigit():
        return int(val)
    return val


async def _scan_range_ids_with_userbot(
    app_client,
    from_chat,
    start_id: int,
    end_id: int,
    *,
    max_posts: int = 100,
) -> dict:
    """Pindai ID post non-service yang eksis dalam rentang [start_id, end_id] via get_chat_history."""
    ids: list[int] = []
    exceeded = False
    fetch_limit = max_posts + 50
    async for msg in app_client.get_chat_history(
        from_chat,
        offset_id=end_id + 1,
        limit=fetch_limit,
    ):
        mid = int(msg.id)
        if mid > end_id:
            continue
        if mid < start_id:
            break
        if getattr(msg, "service", None):
            continue
        ids.append(mid)
        if len(ids) > max_posts:
            exceeded = True
            break
    if exceeded:
        return {"ids": [], "exceeded": True}
    ids.sort()
    return {"ids": ids, "exceeded": False}


async def _forward_ids_with_userbot(
    app_client,
    target_keep: int,
    from_chat,
    m_ids: list[int],
) -> int:
    """Forward daftar message ID melalui userbot dengan chunking & fallback satuan."""
    fwd_count = 0
    chunk_size = 100
    for i in range(0, len(m_ids), chunk_size):
        chunk = m_ids[i : i + chunk_size]
        try:
            res = await app_client.forward_messages(
                chat_id=target_keep,
                from_chat_id=from_chat,
                message_ids=chunk,
            )
            if isinstance(res, list):
                fwd_count += len(res)
            elif res is not None:
                fwd_count += 1
        except Exception as fe:
            fe_str = str(fe).lower()
            log.warning(f"Batch forward failed via userbot ({fe}), falling back to single")
            fatal = any(
                k in fe_str
                for k in (
                    "channel_private",
                    "chat_admin_required",
                    "peer_id_invalid",
                    "username_not_occupied",
                    "chat_forbidden",
                )
            )
            if fatal:
                log.warning(f"Userbot tidak memiliki izin akses ke {from_chat}: {fe}")
                break
            for mid in chunk:
                try:
                    await app_client.forward_messages(
                        chat_id=target_keep,
                        from_chat_id=from_chat,
                        message_ids=[mid],
                    )
                    fwd_count += 1
                    await asyncio.sleep(0.15)
                except Exception as se:
                    se_str = str(se).lower()
                    if any(
                        k in se_str
                        for k in (
                            "channel_private",
                            "chat_admin_required",
                            "peer_id_invalid",
                            "username_not_occupied",
                            "chat_forbidden",
                        )
                    ):
                        break
                    log.debug(f"Userbot skip message {mid}: {se}")
        if i + chunk_size < len(m_ids):
            await asyncio.sleep(1)
    return fwd_count


async def process_userbot_requests(conn):
    import json
    try:
        cur = await conn.execute("SELECT * FROM userbot_requests WHERE status = 'PENDING'")
        pending_rows = await cur.fetchall()
        for row in pending_rows:
            req_id = row["id"]
            chat_id = row["chat_id"]
            action = row["action"]

            # Batas kedaluwarsa: 120 detik untuk FORWARD / SCAN_RANGE / KEEP_TO_POST, 30 detik untuk lainnya
            max_age = (
                120
                if (
                    action.startswith("FORWARD:")
                    or action.startswith("FORWARD_IDS:")
                    or action.startswith("SCAN_RANGE:")
                    or action.startswith("KEEP_TO_POST")
                )
                else 30
            )
            if time.time() - row["created_at"] > max_age:
                await conn.execute(
                    "UPDATE userbot_requests SET status = 'ERROR', result = 'EXPIRED', updated_at = ? WHERE id = ? AND status = 'PENDING'",
                    (time.time(), req_id),
                )
                await conn.commit()
                continue

            # Atomic claim lock: PENDING -> PROCESSING agar tidak dieksekusi ganda
            claim_cur = await conn.execute(
                "UPDATE userbot_requests SET status = 'PROCESSING', updated_at = ? WHERE id = ? AND status = 'PENDING'",
                (time.time(), req_id),
            )
            await conn.commit()
            if getattr(claim_cur, "rowcount", 1) == 0:
                continue

            if action == "GET_MEMBERS":
                log.info(f"Fetching members for chat {chat_id}")
                try:
                    members = []
                    async for member in app.get_chat_members(int(chat_id)):
                        if member.user and not member.user.is_bot and not member.user.is_deleted:
                            members.append(member.user.id)
                    result_json = json.dumps(members)
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (result_json, time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(f"Fetched {len(members)} members for chat {chat_id}")
                except Exception as e:
                    log.error(f"Error fetching members for chat {chat_id}: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
            elif action.startswith("RESOLVE:"):
                usernames_str = action.split(":", 1)[1]
                usernames = [u.strip() for u in usernames_str.split(",") if u.strip()]
                log.info(f"Resolving {len(usernames)} usernames via userbot")
                try:
                    result_data = {}
                    if usernames:
                        try:
                            users = await app.get_users(usernames)
                        except Exception:
                            users = []
                            for uname in usernames:
                                try:
                                    u_single = await app.get_users(uname)
                                    if isinstance(u_single, list):
                                        users.extend(u_single)
                                    elif u_single:
                                        users.append(u_single)
                                except Exception:
                                    pass
                        if not isinstance(users, list):
                            users = [users]
                        for u in users:
                            if not u:
                                continue
                            if getattr(u, "username", None):
                                result_data[u.username.lower()] = u.id
                            for un_obj in (getattr(u, "usernames", None) or []):
                                un_val = getattr(un_obj, "username", None)
                                if un_val:
                                    result_data[un_val.lower()] = u.id
                    result_json = json.dumps(result_data)
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (result_json, time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(f"Resolved {len(result_data)} usernames via userbot")
                except Exception as e:
                    log.error(f"Error resolving usernames via userbot: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
            elif action.startswith("KEEP_TO_POST"):
                # format: KEEP_TO_POST:<last_fwd_id>:<bot_id>[:<skip_id1,skip_id2,...>]
                try:
                    parts = action.split(":", 3)
                    last_fwd_id = int(parts[1]) if len(parts) > 1 and parts[1].isdigit() else 0
                    bot_id = int(parts[2]) if len(parts) > 2 and parts[2].isdigit() and int(parts[2]) > 0 else None
                    skip_ids = None
                    if len(parts) > 3 and parts[3].strip():
                        skip_ids = {
                            int(x.strip())
                            for x in parts[3].split(",")
                            if x.strip().isdigit()
                        }
                    if not bot_id and BOT_TOKEN and ":" in BOT_TOKEN:
                        bot_id = int(BOT_TOKEN.split(":")[0])
                    target_keep = KEEP_CH_ID or int(os.getenv("KEEP_CH_ID", "0") or 0)
                    target_post = POST_CH_ID or int(os.getenv("POST_CH_ID", "0") or 0)
                    if not target_keep or not target_post:
                        raise ValueError("KEEP_CH_ID atau POST_CH_ID belum dikonfigurasi di checker")

                    from bot.jobs import run_keep_forward_with_client
                    res_dict = await run_keep_forward_with_client(
                        app=app,
                        keep_ch_id=target_keep,
                        post_ch_id=target_post,
                        bot_id=bot_id,
                        last_fwd_id=last_fwd_id,
                        skip_ids=skip_ids,
                    )
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(res_dict), time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(f"Userbot KEEP_TO_POST req {req_id} done: forwarded={res_dict.get('forwarded_count', 0)}")
                except Exception as e:
                    log.error(f"Error in userbot KEEP_TO_POST: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
            elif action.startswith("SCAN_RANGE:"):
                # format: SCAN_RANGE:<from_chat>:<start_id>:<end_id>
                try:
                    parts = action.split(":")
                    if len(parts) < 4:
                        raise ValueError(f"Malformed SCAN_RANGE action: expected 4+ parts, got {len(parts)}")
                    from_chat = _parse_from_chat(parts[1])
                    p2, p3 = int(parts[2]), int(parts[3])
                    start_id = min(p2, p3)
                    end_id = max(p2, p3)
                    scan_res = await _scan_range_ids_with_userbot(app, from_chat, start_id, end_id)
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (json.dumps(scan_res), time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(
                        f"Userbot SCAN_RANGE req {req_id} done: count={len(scan_res['ids'])}, exceeded={scan_res['exceeded']}"
                    )
                except Exception as e:
                    log.error(f"Error in userbot SCAN_RANGE: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
            elif action.startswith("FORWARD_IDS:"):
                # format: FORWARD_IDS:<from_chat>:<id1,id2,...>
                try:
                    parts = action.split(":", 2)
                    if len(parts) < 3:
                        raise ValueError(f"Malformed FORWARD_IDS action: expected 3 parts, got {len(parts)}")
                    from_chat = _parse_from_chat(parts[1])
                    m_ids = sorted(set(int(x.strip()) for x in parts[2].split(",") if x.strip()))
                    target_keep = KEEP_CH_ID or int(os.getenv("KEEP_CH_ID", "0"))
                    if not target_keep:
                        raise ValueError("KEEP_CH_ID belum dikonfigurasi di checker")
                    fwd_count = await _forward_ids_with_userbot(app, target_keep, from_chat, m_ids)
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (json.dumps({"forwarded": fwd_count}), time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(f"Userbot forwarded {fwd_count} explicit IDs for req {req_id}")
                except Exception as e:
                    log.error(f"Error in userbot FORWARD_IDS: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
            elif action.startswith("FORWARD:"):
                # format: FORWARD:<from_chat>:<start_id>:<end_id>
                try:
                    parts = action.split(":")
                    if len(parts) < 4:
                        raise ValueError(f"Malformed FORWARD action: expected 4+ parts, got {len(parts)}")
                    from_chat = _parse_from_chat(parts[1])
                    p2, p3 = int(parts[2]), int(parts[3])
                    start_id = min(p2, p3)
                    end_id = max(p2, p3)
                    m_ids = list(range(start_id, end_id + 1))

                    target_keep = KEEP_CH_ID or int(os.getenv("KEEP_CH_ID", "0"))
                    if not target_keep:
                        raise ValueError("KEEP_CH_ID belum dikonfigurasi di checker")

                    fwd_count = await _forward_ids_with_userbot(app, target_keep, from_chat, m_ids)
                    result_json = json.dumps({"forwarded": fwd_count})
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'DONE', result = ?, updated_at = ? WHERE id = ?",
                        (result_json, time.time(), req_id),
                    )
                    await conn.commit()
                    log.info(f"Userbot forwarded {fwd_count} messages for req {req_id}")
                except Exception as e:
                    log.error(f"Error in userbot FORWARD: {e}")
                    await conn.execute(
                        "UPDATE userbot_requests SET status = 'ERROR', result = ?, updated_at = ? WHERE id = ?",
                        (str(e), time.time(), req_id),
                    )
                    await conn.commit()
        return len(pending_rows)
    except Exception as e:
        log.error(f"Error in process_userbot_requests: {e}")
        return 0

async def process_pending_links():
    db = Database()
    conn = await db.connect()
    promo_backoff_until = 0.0
    
    while True:
        pending_count = 0
        userbot_count = 0
        try:
            # Prioritaskan userbot requests terlebih dahulu agar respons perintah interaktif (seperti /pfp) cepat
            userbot_count = await process_userbot_requests(conn)

            # Tunda verifikasi promo bila sedang dalam masa FloodWait agar tidak memblokir antrean IPC
            if time.monotonic() < promo_backoff_until:
                if userbot_count > 0:
                    await asyncio.sleep(1)
                else:
                    await asyncio.sleep(3.5)
                continue

            # Get pending verifications
            cur = await conn.execute("SELECT * FROM promo_verifications WHERE status = 'PENDING'")
            pending_rows = await cur.fetchall()
            pending_count = len(pending_rows)
            
            for row in pending_rows:
                req_id = row["id"]
                main_user_id = row["user_id"]
                link = row["link"]
                promo_type = row.get("promo_type", "lpm")
                created_at = row["created_at"]
                
                # Check expiration (2 days)
                if time.time() - created_at > 2 * 24 * 3600:
                    await conn.execute("UPDATE promo_verifications SET status = 'EXPIRED' WHERE id = ?", (req_id,))
                    await conn.commit()
                    continue

                # Atomic claim lock: transition from PENDING -> PROCESSING
                claim_cur = await conn.execute(
                    "UPDATE promo_verifications SET status = 'PROCESSING' WHERE id = ? AND status = 'PENDING'",
                    (req_id,)
                )
                await conn.commit()
                if getattr(claim_cur, "rowcount", 1) == 0:
                    continue

                log.info(f"Checking {promo_type} link {link} for user {main_user_id}...")
                
                lpm_keyword = await db.get_setting(conn, "promo_lpm_keyword", "dhruva")
                story_post_link = await db.get_setting(conn, "promo_story_post", "")

                if promo_type == "story":
                    match = re.search(r"t\.me/([^/]+)/s/(\d+)", link)
                    if not match:
                        await conn.execute("UPDATE promo_verifications SET status = 'INVALID_URL' WHERE id = ?", (req_id,))
                        await conn.commit()
                        await asyncio.to_thread(requests.post,
                            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": main_user_id,
                                "text": f"❌ Gagal memvalidasi link {link}\n\nFormat link Story tidak dikenali. (Pastikan format: t.me/username/s/123)"
                            }
                        )
                        continue
                        
                    username = match.group(1)
                    story_id = int(match.group(2))
                    
                    try:
                        stories = await app.get_stories(username, [story_id])
                        if not stories or not stories[0]:
                            await conn.execute("UPDATE promo_verifications SET status = 'NOT_FOUND' WHERE id = ?", (req_id,))
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nStory tidak ditemukan atau akun di-private."
                                }
                            )
                            continue
                            
                        story = stories[0]
                        sender_id = story.from_user.id if story.from_user else None
                        
                        valid_sender = False
                        if sender_id == main_user_id:
                            valid_sender = True
                        else:
                            linked_accounts = await db.get_linked_accounts(conn, main_user_id)
                            if sender_id in linked_accounts:
                                valid_sender = True
                                
                        if not valid_sender:
                            await conn.execute("UPDATE promo_verifications SET status = 'SENDER_MISMATCH' WHERE id = ?", (req_id,))
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nPengirim Story bukan akun utamamu dan bukan dari Akun Kerja yang tertaut."
                                }
                            )
                            continue

                        # Check MediaAreaChannelPost
                        target_match = re.search(r"t\.me/([^/]+)/(\d+)", story_post_link)
                        has_channel_post = False
                        
                        if target_match:
                            target_channel = target_match.group(1)
                            target_msg_id = int(target_match.group(2))
                            
                            try:
                                target_chat = await app.get_chat(target_channel)
                                target_channel_id = target_chat.id
                            except:
                                target_channel_id = None

                            if story.media_areas:
                                for area in story.media_areas:
                                    # MediaAreaChannelPost has chat and message_id in pyrofork
                                    area_chat = getattr(area, "chat", None)
                                    area_channel_id = area_chat.id if area_chat else getattr(area, "channel_id", None)
                                    area_msg_id = getattr(area, "message_id", None)
                                    
                                    # Sometimes API returns channel_id as raw ID without -100 prefix, so we check carefully
                                    if area_channel_id and area_msg_id:
                                        if str(area_channel_id).replace("-100", "") == str(target_channel_id).replace("-100", "") and area_msg_id == target_msg_id:
                                            has_channel_post = True
                                            break
                                            
                        if not has_channel_post:
                            await conn.execute("UPDATE promo_verifications SET status = 'NO_KEYWORD' WHERE id = ?", (req_id,))
                            await conn.commit()
                            reason = f"(Harus memuat repost dari: {story_post_link})" if story_post_link else "(Link target belum disetel oleh admin)"
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nStory kamu tidak memuat (repost) postingan yang sesuai. {reason}"
                                }
                            )
                            continue
                            
                        # VALID STORY
                        cur_v = await conn.execute("UPDATE promo_verifications SET status = 'VALID' WHERE id = ? AND status = 'PROCESSING'", (req_id,))
                        if getattr(cur_v, "rowcount", 1) > 0:
                            await db.add_agra(
                                conn,
                                target_id=main_user_id,
                                actor_id=main_user_id,
                                amount=3,
                                description="Reward promosi Story",
                                chat_id=None,
                                message_id=None
                            )
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"✅ Link Story kamu berhasil divalidasi!\n{link}\nKamu mendapatkan +3 Agra."
                                }
                            )
                        
                    except errors.FloodWait as e:
                        wait_s = max(1.0, float(getattr(e, "value", 5) or 5))
                        log.warning(f"FloodWait {promo_type}: backoff promo queue {wait_s}s (IPC tetap aktif)")
                        await conn.execute("UPDATE promo_verifications SET status = 'PENDING' WHERE id = ? AND status = 'PROCESSING'", (req_id,))
                        await conn.commit()
                        promo_backoff_until = max(promo_backoff_until, time.monotonic() + wait_s)
                        break
                    except Exception as e:
                        log.error(f"Error reading story {link}: {e}")
                        await conn.execute("UPDATE promo_verifications SET status = 'ERROR' WHERE id = ?", (req_id,))
                        await conn.commit()
                        await asyncio.to_thread(requests.post,
                            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": main_user_id,
                                "text": f"❌ Gagal memvalidasi link {link}\n\nTerjadi kesalahan sistem saat mencoba membaca Story-mu. Pastikan akun tidak di-private atau silakan hubungi admin jika ini terus terjadi."
                            }
                        )

                else:
                    # LPM Logic
                    match = re.search(r"t\.me/([^/]+)/(\d+)", link)
                    if not match:
                        await conn.execute("UPDATE promo_verifications SET status = 'INVALID_URL' WHERE id = ?", (req_id,))
                        await conn.commit()
                        await asyncio.to_thread(requests.post,
                            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": main_user_id,
                                "text": f"❌ Gagal memvalidasi link {link}\n\nFormat link tidak dikenali. Pastikan itu adalah link ke spesifik pesan (contoh: https://t.me/GrupName/123)"
                            }
                        )
                        continue
                        
                    chat_id = match.group(1)
                    msg_id = int(match.group(2))
                    
                    if chat_id == "c":
                        await conn.execute("UPDATE promo_verifications SET status = 'PRIVATE_GROUP_NOT_SUPPORTED' WHERE id = ?", (req_id,))
                        await conn.commit()
                        await asyncio.to_thread(requests.post,
                            f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                            json={
                                "chat_id": main_user_id,
                                "text": f"❌ Gagal memvalidasi link {link}\n\nLink dari grup Private tidak dapat dibaca oleh bot. Pastikan promosi dilakukan di Grup Publik."
                            }
                        )
                        continue

                    try:
                        msg = await app.get_messages(chat_id, msg_id)
                        if not msg or msg.empty:
                            await conn.execute("UPDATE promo_verifications SET status = 'NOT_FOUND' WHERE id = ?", (req_id,))
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nPesan tidak ditemukan atau grup tersebut bersifat private/tidak bisa diakses oleh bot."
                                }
                            )
                            continue
                            
                        text = msg.text or msg.caption or ""
                        sender_id = msg.from_user.id if msg.from_user else None
                        
                        if lpm_keyword.lower() not in text.lower():
                            await conn.execute("UPDATE promo_verifications SET status = 'NO_KEYWORD' WHERE id = ?", (req_id,))
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nSepertinya bukan teks promosi yang sesuai. Pastikan Anda menyebarkan postingan promosi yang benar."
                                }
                            )
                            continue
                            
                        valid_sender = False
                        if sender_id == main_user_id:
                            valid_sender = True
                        else:
                            linked_accounts = await db.get_linked_accounts(conn, main_user_id)
                            if sender_id in linked_accounts:
                                valid_sender = True
                                
                        if not valid_sender:
                            await conn.execute("UPDATE promo_verifications SET status = 'SENDER_MISMATCH' WHERE id = ?", (req_id,))
                            await conn.commit()
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"❌ Gagal memvalidasi link {link}\n\nPengirim pesan bukan akun utamamu dan bukan dari Akun Kerja yang sudah ditautkan."
                                }
                            )
                            continue
                            
                        cur_v = await conn.execute("UPDATE promo_verifications SET status = 'VALID' WHERE id = ? AND status = 'PROCESSING'", (req_id,))
                        if getattr(cur_v, "rowcount", 1) > 0:
                            await db.add_agra(
                                conn,
                                target_id=main_user_id,
                                actor_id=main_user_id,
                                amount=1,
                                description="Reward promosi LPM",
                                chat_id=None,
                                message_id=None
                            )
                            await conn.commit()
                            log.info(f"Link {link} VALID. +1 Agra for {main_user_id}")
                            
                            await asyncio.to_thread(requests.post,
                                f"https://api.telegram.org/bot{BOT_TOKEN}/sendMessage",
                                json={
                                    "chat_id": main_user_id,
                                    "text": f"✅ Link LPM kamu berhasil divalidasi!\n{link}\nKamu mendapatkan +1 Agra."
                                }
                            )
                        
                    except errors.FloodWait as e:
                        wait_s = max(1.0, float(getattr(e, "value", 5) or 5))
                        log.warning(f"FloodWait {promo_type}: backoff promo queue {wait_s}s (IPC tetap aktif)")
                        await conn.execute("UPDATE promo_verifications SET status = 'PENDING' WHERE id = ? AND status = 'PROCESSING'", (req_id,))
                        await conn.commit()
                        promo_backoff_until = max(promo_backoff_until, time.monotonic() + wait_s)
                        break
                    except Exception as e:
                        log.error(f"Error reading message {link}: {e}")
                        await conn.execute("UPDATE promo_verifications SET status = 'ERROR' WHERE id = ?", (req_id,))
                        await conn.commit()

        except Exception as e:
            log.error(f"Database error in checker loop: {e}")
            
        # Adaptive polling delay:
        # Jika ada antrean yang diproses, segera loop kembali (1s) agar antrean cepat selesai.
        # Jika idle (tidak ada antrean), jeda 3.5 detik untuk menghemat kueri ke Turso.
        if pending_count > 0 or userbot_count > 0:
            await asyncio.sleep(1)
        else:
            await asyncio.sleep(3.5)

async def main():
    log.info("Starting Pyrogram Checker...")
    await app.start()
    log.info("Pyrogram logged in successfully. Starting polling loop...")
    try:
        await process_pending_links()
    except (KeyboardInterrupt, SystemExit):
        pass
    finally:
        await app.stop()

if __name__ == "__main__":
    app.run(main())
