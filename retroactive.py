import hashlib
import os
import time
from datetime import datetime
from collections import defaultdict

from aqt import mw
from aqt.qt import QProgressDialog, Qt, QCoreApplication, QAction
from aqt.utils import askUser, showInfo
from aqt.operations import QueryOp

from .session import Session
from .api import send_session_batch, send_session_payload
from .ui import get_anki_version

addon_dir = os.path.dirname(__file__)
RETROACTIVE_BATCH_SIZE = 100
SINGLE_FALLBACK_PACE_SECONDS = 1.05
MAX_EXTERNAL_ID_LEN = 128


def _bounded_external_id(raw_id: str) -> str:
    if len(raw_id) <= MAX_EXTERNAL_ID_LEN:
        return raw_id
    digest = hashlib.sha256(raw_id.encode("utf-8")).hexdigest()[:12]
    prefix_len = MAX_EXTERNAL_ID_LEN - len(digest) - 1
    return f"{raw_id[:prefix_len]}_{digest}"

def resolve_deck_language(deck_name: str, tracked_decks: dict, default_language_id: str = "") -> tuple[str, str]:
    """Resolve (language_id, language_name) strings from trackedDecks config or parent deck hierarchy."""
    deck_entry = tracked_decks.get(deck_name) if tracked_decks else None
    if not deck_entry and tracked_decks:
        parts = deck_name.split('::')
        while parts:
            partial_name = '::'.join(parts)
            if partial_name in tracked_decks:
                deck_entry = tracked_decks[partial_name]
                break
            parts.pop()

    fallback_name = deck_name.split('::')[0] if deck_name else "Unknown"
    if isinstance(deck_entry, dict):
        lang_id = deck_entry.get("languageId") or default_language_id or ""
        lang_name = deck_entry.get("languageName") or fallback_name
    elif isinstance(deck_entry, str):
        lang_id = deck_entry or default_language_id or ""
        lang_name = fallback_name
    else:
        lang_id = default_language_id or ""
        lang_name = fallback_name

    return str(lang_id), str(lang_name)

def run_retroactive_sync():
    config = mw.addonManager.getConfig(addon_dir) or {}
    last_sync = config.get("retroactiveSyncDate")
    
    query = "SELECT id, cid, time, type FROM revlog"
    if last_sync:
        try:
            dt = datetime.fromisoformat(last_sync)
            ms = int(dt.timestamp() * 1000)
            query += f" WHERE id > {ms}"
        except Exception:
            pass
            
    query += " ORDER BY id ASC"
    rows = mw.col.db.all(query)
    
    if not rows:
        showInfo("No historical reviews found to sync.")
        return

    if not askUser(f"Scan {len(rows)} historical Anki review events and sync matching tracked decks to Hinabi?"):
        return
        
    from .tracker import tracker_instance
    
    def process_and_sync(col):
        cache_skill = {}
        
        def get_skill_lang_deck(cid):
            if cid in cache_skill: return cache_skill[cid]
            try:
                card = col.getCard(cid)
                deck = col.decks.name(card.did)
                
                tracked_decks = config.get("trackedDecks", {})
                if not tracked_decks:
                    cache_skill[cid] = (None, None, None, None)
                    return None, None, None, None
                if deck not in tracked_decks:
                    # Check parents
                    parts = deck.split('::')
                    is_tracked = False
                    while parts:
                        partial_name = '::'.join(parts)
                        if partial_name in tracked_decks:
                            is_tracked = True
                            break
                        parts.pop()
                    if not is_tracked:
                        cache_skill[cid] = (None, None, None, None)
                        return None, None, None, None
                
                skill = tracker_instance._get_skill(card, deck)
                lang_id, lang_name = resolve_deck_language(
                    deck,
                    tracked_decks,
                    config.get("languageId", ""),
                )
            except Exception:
                cache_skill[cid] = (None, None, None, None)
                return None, None, None, None
            cache_skill[cid] = (skill, lang_id, lang_name, deck)
            return skill, lang_id, lang_name, deck

        grouped = defaultdict(lambda: {
            "reviews": 0, "new": 0, "lapses": 0, 
            "time_ms": 0, "first_id": float('inf'), "last_id": 0,
            "skills": set(), "decks": set()
        })
        
        for row in rows:
            log_id, cid, time_ms, rev_type = row
            dt = datetime.fromtimestamp(log_id / 1000.0).astimezone()
            date_str = dt.strftime("%Y-%m-%d")
            
            skill, lang_id, lang_name, deck = get_skill_lang_deck(cid)
            if not skill or not lang_id:
                continue
                
            key = (date_str, lang_id, lang_name, deck)
            
            g = grouped[key]
            g["reviews"] += 1
            if rev_type == 0: g["new"] += 1
            if rev_type == 2: g["lapses"] += 1
            g["time_ms"] += time_ms
            g["first_id"] = min(g["first_id"], log_id)
            g["last_id"] = max(g["last_id"], log_id)
            g["skills"].add(skill)
            g["decks"].add(deck)
            
        anki_ver = get_anki_version()
        prepared = []

        # Sort chronologically by last revlog id so contiguous watermark advances safely
        sorted_groups = sorted(grouped.items(), key=lambda item: (item[1]["last_id"], item[0][0]))

        for key, data in sorted_groups:
            date_str, lang_id, lang_name, deck = key
            duration_sec = min(172800, data["time_ms"] // 1000)
            if not str(lang_id).strip() or not data["skills"] or duration_sec <= 0:
                continue

            dt_start = datetime.fromtimestamp(data["first_id"] / 1000.0).astimezone()
            dt_end = datetime.fromtimestamp(data["last_id"] / 1000.0).astimezone()

            safe_lang = "".join([c if c.isalnum() or c == "-" else "_" for c in str(lang_id)])
            safe_deck = "".join([c if c.isalnum() else "_" for c in str(deck)])
            ext_id = _bounded_external_id(f"retro-{date_str}-{safe_lang}-{safe_deck}")

            s = Session(
                session_id=ext_id,
                started_at=dt_start,
                ended_at=dt_end,
                is_manual=False
            )
            s.skills_used = data["skills"]
            s.decks = {deck}
            s.language_id = lang_id
            s.language_name = lang_name
            s.total_reviews = data["reviews"]
            s.new_cards = data["new"]
            s.lapses = data["lapses"]

            payload = s.to_payload(anki_ver)
            payload["durationSeconds"] = duration_sec
            payload["metadata"]["retroactive"] = True
            prepared.append((data["last_id"], payload))

        sent_count = 0
        created_count = 0
        duplicate_count = 0
        latest_sync_time = 0
        had_failure = False

        idx = 0
        use_single_fallback = False
        total_prepared = len(prepared)

        while idx < total_prepared and not use_single_fallback:
            chunk = prepared[idx:idx + RETROACTIVE_BATCH_SIZE]
            chunk_payloads = [item[1] for item in chunk]
            ok, feedback, status_code = send_session_batch(chunk_payloads)

            if ok:
                sent_count += len(chunk)
                if isinstance(feedback, dict):
                    created_count += int(feedback.get("syncedCount", len(chunk)))
                    duplicate_count += int(feedback.get("ignoredDuplicates", 0))
                else:
                    created_count += len(chunk)
                latest_sync_time = max(latest_sync_time, *(item[0] for item in chunk))
                idx += len(chunk)
                if idx < total_prepared:
                    time.sleep(0.25)
            elif status_code == 404:
                use_single_fallback = True
            else:
                had_failure = True
                break

        if use_single_fallback:
            while idx < total_prepared:
                last_id, payload = prepared[idx]
                if send_session_payload(payload):
                    sent_count += 1
                    created_count += 1
                    latest_sync_time = max(latest_sync_time, last_id)
                    idx += 1
                    if idx < total_prepared:
                        time.sleep(SINGLE_FALLBACK_PACE_SECONDS)
                else:
                    had_failure = True
                    break

        return sent_count, created_count, duplicate_count, latest_sync_time, total_prepared, had_failure

    def on_sync_complete(res):
        sent_count, created_count, duplicate_count, latest_sync_time, total_groups, had_failure = res
        if latest_sync_time > 0:
            config["retroactiveSyncDate"] = datetime.fromtimestamp(latest_sync_time / 1000.0).astimezone().isoformat()
            mw.addonManager.writeConfig(addon_dir, config)

        summary = f"Processed {sent_count} of {total_groups} daily session summaries."
        if duplicate_count > 0:
            summary += f"\n({created_count} new, {duplicate_count} already synced)"
        if had_failure:
            showInfo(f"Retroactive sync paused early due to an API error.\n{summary}\nRe-run Tools > Hinabi: Sync Historical Reviews... to resume cleanly.")
        else:
            showInfo(f"Retroactive sync complete!\n{summary}")

    QueryOp(
        parent=mw,
        op=process_and_sync,
        success=on_sync_complete
    ).with_progress("Processing & Syncing historical reviews...").run_in_background()

def setup_retroactive_ui():
    action = QAction("Hinabi: Sync Historical Reviews...", mw)
    action.triggered.connect(run_retroactive_sync)
    mw.form.menuTools.addAction(action)
