import asyncio
import importlib.util
import json
import os
import re
import shutil
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import unquote, urlparse
from zoneinfo import ZoneInfo
import httpx

# --- CONFIGURAZIONE ---
CHANNELS_JS_URL = "https://guidatv-omega.vercel.app/channels.js"
BASE_GUIDES_URL = "https://guidatv-omega.vercel.app/output/guides/"
OUTPUT_DIR = Path("Archivio")
FILL_DIR = Path("fill")
FILL_SOURCE_FILENAME = "source.txt"
BACKUP_DIR = Path("backup")
INDEX_FILENAME = Path("index_structure.json")
MAX_WORKERS = 30
MAX_RETRIES = 5

# Dimensione del blocco dei giorni (puoi impostarlo a 14, 45, 75, ecc.)
BLOCK_DAYS = 120

# Unione canali: imposta a False per saltare il processo, oppure indica una lista di coppie
# (canale_principale, canale_secondario_da_unire_e_rimuovere).
# Esempio: [("Italiana", "Rai Scuola")]
MERGE_CHANNELS = False

# --- COSTANTI E REGEX PRE-COMPILATE ---
ROME_TZ = ZoneInfo("Europe/Rome")
HAS_H2 = importlib.util.find_spec("h2") is not None

SANITIZE_REGEX = re.compile(r'[\\/*?:"<>|]')
BLOCK_HEADER_REGEX = re.compile(r'^={50}\n📅 DATA: (\d{4}-\d{2}-\d{2})\n={50}\n', re.MULTILINE)
SINGLE_DAY_FILE_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}\.txt$')
BLOCK_FILE_REGEX = re.compile(r'^\d{4}-\d{2}-\d{2}_to_\d{4}-\d{2}-\d{2}\.txt$')
OLD_DAY_HEADER_REGEX = re.compile(r'^Guida TV per .*? - \d{4}-\d{2}-\d{2}\n={50}\n')
JS_OBJECT_REGEX = re.compile(r'\{(.*?)\}', re.DOTALL)
JS_FIELD_REGEXES = {
    key: re.compile(rf'["\']?{key}["\']?\s*:\s*["\'](.*?)["\']')
    for key in ("name", "site_id", "alt")
}
JS_CHN_REGEX = re.compile(r'["\']?chn["\']?\s*:\s*["\']?(\d+)["\']?')
SKY_REGEX = re.compile(r'\bS\d+\s*E?p?\d+', re.IGNORECASE)
EVENT_TIME_REGEX = re.compile(r'^.{2,5}\s*-\s*.{2,5}\s*-')
ALT_CHANNEL_SUFFIX_REGEX = re.compile(
    r'(?:\s*\((?:fonte alternativa|alt(?:ernativ[ao])?)(?:\s*\d+)?\)|(?:\s+|\s*-\s*)alt(?:\s*\d+)?)$',
    re.IGNORECASE,
)


def sanitize_filename(name):
    name = SANITIZE_REGEX.sub('', name)
    return name.strip()


def atomic_write_text(file_path, content):
    """Scrive il contenuto su file in modo atomico tramite file temporaneo."""
    file_path = Path(file_path)
    file_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_fd, tmp_name = tempfile.mkstemp(
        dir=file_path.parent,
        prefix=f".{file_path.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(tmp_fd, 'w', encoding='utf-8') as f:
            f.write(content)
        os.replace(tmp_path, file_path)
    except Exception:
        tmp_path.unlink(missing_ok=True)
        raise


# --- GESTIONE DEI BLOCCHI DI GIORNI ---

def get_day_block_key(date_str):
    """Calcola la chiave del blocco (anno, indice_blocco) basata su BLOCK_DAYS."""
    dt = datetime.strptime(date_str, "%Y-%m-%d")
    doy = dt.timetuple().tm_yday  # Giorno dell'anno (1-365/366)
    block_idx = (doy - 1) // BLOCK_DAYS
    return (dt.year, block_idx)


def get_block_filename_from_dates(dates):
    """Restituisce il nome del file a blocchi usando il primo e l'ultimo giorno effettivamente presenti."""
    min_date = min(dates)
    max_date = max(dates)
    return f"{min_date}_to_{max_date}.txt"


def _map_block_files_by_key(folder):
    """Mappa i file a blocchi esistenti nella cartella canale per block_key."""
    files_by_key = {}
    if not folder.exists() or not folder.is_dir():
        return files_by_key

    for fp in sorted(folder.iterdir()):
        if not fp.is_file() or not BLOCK_FILE_REGEX.match(fp.name):
            continue
        start_str = fp.name[:10]
        end_str = fp.name[14:24]
        try:
            k_start = get_day_block_key(start_str)
            k_end = get_day_block_key(end_str)
        except ValueError:
            continue

        if k_start == k_end:
            files_by_key.setdefault(k_start, []).append(fp)
        else:
            parsed = parse_block_file(fp.read_text(encoding='utf-8'))
            for d_str in parsed:
                try:
                    dk = get_day_block_key(d_str)
                except ValueError:
                    continue
                bucket = files_by_key.setdefault(dk, [])
                if fp not in bucket:
                    bucket.append(fp)
    return files_by_key


def parse_block_file(text):
    """Divide il file a blocchi in un dizionario { 'YYYY-MM-DD': 'Testo del giorno' }."""
    days = {}
    parts = BLOCK_HEADER_REGEX.split(text)

    for i in range(1, len(parts), 2):
        date_str = parts[i]
        content = parts[i + 1].strip()
        days[date_str] = content
    return days


def save_block_file(file_path, days_dict):
    """Salva il dizionario dei giorni nel formato a blocchi con il separatore grafico."""
    final_text = []
    for date_str in sorted(days_dict.keys()):
        header = f"{'='*50}\n📅 DATA: {date_str}\n{'='*50}\n"
        final_text.append(header + days_dict[date_str] + "\n\n")

    atomic_write_text(file_path, "".join(final_text).strip() + "\n")


# --- INTEGRAZIONE DA CARTELLA FILL E BACKUP ---

def _get_merge_pairs():
    """Restituisce la lista di coppie (canale_destinazione, canale_sorgente) da MERGE_CHANNELS."""
    if not MERGE_CHANNELS:
        return []
    if (
        isinstance(MERGE_CHANNELS, (tuple, list))
        and len(MERGE_CHANNELS) == 2
        and all(isinstance(x, str) for x in MERGE_CHANNELS)
    ):
        candidates = [tuple(MERGE_CHANNELS)]
    elif isinstance(MERGE_CHANNELS, (tuple, list)):
        candidates = list(MERGE_CHANNELS)
    else:
        return []

    pairs = []
    for item in candidates:
        if isinstance(item, (tuple, list)) and len(item) == 2:
            target, source = item
            if isinstance(target, str) and isinstance(source, str) and target.strip() and source.strip():
                pairs.append((target.strip(), source.strip()))
    return pairs


def _norm_channel_key(name):
    if not name:
        return ""
    return re.sub(r'[\s._+\'-]+', '', str(name).casefold())


def _is_alternative_source_name(name):
    if not name:
        return False
    low = str(name).casefold()
    return "fonte alternativa" in low or "(alt" in low


def _channel_candidate_keys(name):
    base = _norm_channel_key(name)
    if not base:
        return []
    keys = [base]
    if base.endswith("hd") and len(base) > 2:
        keys.append(base[:-2])
    num_words = (("uno", "1"), ("due", "2"), ("tre", "3"), ("quattro", "4"), ("cinque", "5"))
    expanded = []
    for k in keys:
        for word, digit in num_words:
            if k.endswith(word) and len(k) > len(word):
                expanded.append(k[:-len(word)] + digit)
            elif k.endswith(digit) and len(k) > len(digit):
                expanded.append(k[:-len(digit)] + word)
    for k in expanded:
        if k not in keys:
            keys.append(k)
    return keys


def _resolve_fill_channel_name(channel_name=None, channel_tag=None, stem=None, channels=None):
    """Collega dinamicamente il JSON in fill/ alla cartella canale in Archivio ignorando fonti alternative."""
    raw_inputs = [v for v in (channel_name, channel_tag, stem) if v and not _is_alternative_source_name(v)]
    exact_keys = [_norm_channel_key(v) for v in raw_inputs if _norm_channel_key(v)]
    all_keys = []
    for v in raw_inputs:
        for k in _channel_candidate_keys(v):
            if k not in all_keys:
                all_keys.append(k)

    if OUTPUT_DIR.exists():
        valid_dirs = [d.name for d in OUTPUT_DIR.iterdir() if d.is_dir() and not _is_alternative_source_name(d.name)]
        for k in exact_keys:
            matches = [d for d in valid_dirs if _norm_channel_key(d) == k]
            if matches:
                return sorted(matches)[0]
        dir_matches = []
        for d in valid_dirs:
            d_keys = _channel_candidate_keys(d)
            for idx, k in enumerate(all_keys):
                if k in d_keys:
                    dir_matches.append((idx, "hd" in d.casefold(), len(d), d))
                    break
        if dir_matches:
            dir_matches.sort()
            return dir_matches[0][3]

    valid_chs = [
        ch for ch in (channels or [])
        if not ch.get("json_suffix") and not _is_alternative_source_name(ch.get("name"))
    ]
    for k in exact_keys:
        for ch in valid_chs:
            if _norm_channel_key(ch.get("name")) == k or _norm_channel_key(ch.get("site_id")) == k:
                return sanitize_filename(ch["name"])

    ch_matches = []
    for ch in valid_chs:
        c_keys = set(_channel_candidate_keys(ch.get("name"))) | set(_channel_candidate_keys(ch.get("site_id")))
        for idx, k in enumerate(all_keys):
            if k in c_keys:
                ch_matches.append((idx, "hd" in ch["name"].casefold(), len(ch["name"]), ch["name"]))
                break
    if ch_matches:
        ch_matches.sort()
        return sanitize_filename(ch_matches[0][3])

    merge_names = []
    for target_name, source_name in _get_merge_pairs():
        for name in (target_name, source_name):
            if name and not _is_alternative_source_name(name) and name not in merge_names:
                merge_names.append(name)

    for k in exact_keys:
        for m_name in merge_names:
            if _norm_channel_key(m_name) == k:
                return sanitize_filename(m_name)

    m_matches = []
    for m_name in merge_names:
        m_keys = _channel_candidate_keys(m_name)
        for idx, k in enumerate(all_keys):
            if k in m_keys:
                m_matches.append((idx, "hd" in m_name.casefold(), len(m_name), m_name))
                break
    if m_matches:
        m_matches.sort()
        return sanitize_filename(m_matches[0][3])

    fallback = channel_name or channel_tag or stem
    return sanitize_filename(fallback)


def _parse_fill_iso_datetime(iso_str):
    if not iso_str or not isinstance(iso_str, str):
        return None
    s = iso_str[:-1] + "+00:00" if iso_str.endswith("Z") else iso_str
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is not None:
        return dt.astimezone(ROME_TZ)
    return dt.replace(tzinfo=ROME_TZ)


def _build_fill_days(json_data):
    """Converte i programmi di un JSON in { 'YYYY-MM-DD': testo_giorno }."""
    if not isinstance(json_data, dict):
        return {}

    grouped = {}
    if isinstance(json_data.get("programs"), list):
        for prog in json_data["programs"]:
            if not isinstance(prog, dict):
                continue
            start = prog.get("starttime") or prog.get("start")
            end = prog.get("endtime") or prog.get("end")
            if not start or not end:
                continue
            try:
                start_dt = _parse_fill_iso_datetime(start)
                _parse_fill_iso_datetime(end)
            except ValueError:
                continue
            if start_dt is None:
                continue

            date_str = start_dt.strftime("%Y-%m-%d")
            title = " ".join(str(get_best_title(prog)).split())
            syn = " ".join(str(get_synopsis(prog)).split())
            grouped.setdefault(date_str, []).append({
                "start": start,
                "end": end,
                "title": title,
                "synopsis": syn,
                "_sort_utc": start_dt.astimezone(timezone.utc),
            })
    elif isinstance(json_data.get("events_by_date"), dict):
        for date_str, progs in json_data["events_by_date"].items():
            try:
                datetime.strptime(date_str, "%Y-%m-%d")
            except (ValueError, TypeError):
                continue
            if not isinstance(progs, list):
                continue
            for prog in progs:
                if not isinstance(prog, dict):
                    continue
                start = prog.get("starttime") or prog.get("start")
                end = prog.get("endtime") or prog.get("end")
                if not start or not end:
                    continue
                try:
                    start_dt = _parse_fill_iso_datetime(start)
                    _parse_fill_iso_datetime(end)
                except ValueError:
                    continue
                if start_dt is None:
                    continue
                title = " ".join(str(get_best_title(prog)).split())
                syn = " ".join(str(get_synopsis(prog)).split())
                grouped.setdefault(date_str, []).append({
                    "start": start,
                    "end": end,
                    "title": title,
                    "synopsis": syn,
                    "_sort_utc": start_dt.astimezone(timezone.utc),
                })

    days_text = {}
    for date_str, day_progs in grouped.items():
        day_progs.sort(key=lambda x: x["_sort_utc"])
        lines = []
        for prog in day_progs:
            lines.append(f"{format_time(prog['start'])} - {format_time(prog['end'])} - {prog['title']}")
            if prog["synopsis"]:
                lines.append(prog["synopsis"])
            lines.append("-" * 50)
        if lines:
            days_text[date_str] = "\n".join(lines)

    return days_text


def _should_merge_fill_day(existing_text, new_text):
    """Decide se sostituire un giorno gia' presente senza perdere sinossi o palinsesti migliori."""
    if existing_text == new_text:
        return False
    old_e = analyze_schedule_text(existing_text)
    new_e = analyze_schedule_text(new_text)
    if not new_e:
        return False
    if not old_e:
        return True
    old_syn = sum(1 for e in old_e if e["has_synopsis"])
    new_syn = sum(1 for e in new_e if e["has_synopsis"])
    if len(new_e) > len(old_e):
        return new_syn >= old_syn or len(old_e) < len(new_e) * 0.7
    if len(new_e) == len(old_e) and new_syn > old_syn:
        return True
    return False


def _backup_channel_txt_files(channel_folder, safe_name, backup_session_dir):
    """Archivia i file TXT originali del canale prima della fusione."""
    if not channel_folder.exists():
        return 0
    txt_files = sorted(f for f in channel_folder.iterdir() if f.is_file() and f.suffix == ".txt")
    if not txt_files:
        return 0
    target_backup_dir = backup_session_dir / safe_name
    target_backup_dir.mkdir(parents=True, exist_ok=True)
    for txt_file in txt_files:
        shutil.copy2(txt_file, target_backup_dir / txt_file.name)
    return len(txt_files)


def _read_fill_source_urls(source_path):
    """Legge i link diretti da fill/source.txt ignorando righe vuote e commenti."""
    if not source_path.exists() or not source_path.is_file():
        return []
    urls = []
    for raw_line in source_path.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith(("http://", "https://")):
            urls.append(line)
        else:
            print(f"FILL source.txt: riga ignorata (non e' un URL valido): {line}")
    return list(dict.fromkeys(urls))


async def _fetch_fill_json_url(client, sem, url):
    """Scarica un file JSON diretto indicato in fill/source.txt."""
    async with sem:
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.get(url, timeout=120.0, follow_redirects=True)
                resp.raise_for_status()
                return url, resp.json(), None
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                    return url, None, f"HTTP {e.response.status_code}"
            except (httpx.RequestError, ValueError) as e:
                if attempt == MAX_RETRIES - 1:
                    return url, None, str(e)
            await asyncio.sleep(1.0 * (2 ** attempt))
    return url, None, "Errore sconosciuto"


def _merge_fill_targets(fill_targets):
    """Esegue backup TXT e fonde tutti i target validi raccolti da fill/."""
    if not fill_targets:
        return

    stamp = datetime.now(ROME_TZ).strftime("%Y%m%d_%H%M%S")
    backup_session_dir = BACKUP_DIR / stamp
    suffix = 1
    while backup_session_dir.exists():
        backup_session_dir = BACKUP_DIR / f"{stamp}_{suffix}"
        suffix += 1
    backup_initialized = False

    print(f"Rilevata cartella '{FILL_DIR}' ({len(fill_targets)} sorgenti JSON). Avvio integrazione archivi...")

    backed_up_channels = set()
    for src_name, safe_name, days_text in fill_targets:
        folder = OUTPUT_DIR / safe_name

        blocks_data = {}
        for date_str, day_text in days_text.items():
            try:
                block_key = get_day_block_key(date_str)
            except ValueError:
                continue
            blocks_data.setdefault(block_key, {})[date_str] = day_text

        existing_files_by_key = _map_block_files_by_key(folder)
        pending_writes = []
        days_created = 0
        days_updated = 0

        for block_key, days_dict in blocks_data.items():
            matching_files = existing_files_by_key.get(block_key, [])
            existing_days = {}
            single_block_old_files = []
            for fp in matching_files:
                try:
                    k_s = get_day_block_key(fp.name[:10])
                    k_e = get_day_block_key(fp.name[14:24])
                except ValueError:
                    k_s = k_e = None
                for d_str, content in parse_block_file(fp.read_text(encoding="utf-8")).items():
                    try:
                        if get_day_block_key(d_str) == block_key:
                            existing_days[d_str] = content
                    except ValueError:
                        continue
                if k_s == k_e == block_key:
                    single_block_old_files.append(fp)

            file_changed = False
            for date_str, new_day_text in days_dict.items():
                if date_str not in existing_days:
                    existing_days[date_str] = new_day_text
                    file_changed = True
                    days_created += 1
                elif _should_merge_fill_day(existing_days[date_str], new_day_text):
                    existing_days[date_str] = new_day_text
                    file_changed = True
                    days_updated += 1

            if file_changed and existing_days:
                expected_path = folder / get_block_filename_from_dates(existing_days.keys())
                pending_writes.append((expected_path, existing_days, single_block_old_files))

        if pending_writes:
            if not backup_initialized:
                backup_session_dir.mkdir(parents=True, exist_ok=True)
                backup_initialized = True
            if safe_name not in backed_up_channels:
                backed_count = _backup_channel_txt_files(folder, safe_name, backup_session_dir)
                backed_up_channels.add(safe_name)
                if backed_count > 0:
                    print(f"BACKUP: salvati {backed_count} file TXT originali per '{safe_name}' in '{backup_session_dir}'.")

            folder.mkdir(parents=True, exist_ok=True)
            for expected_path, updated_days, old_files in pending_writes:
                save_block_file(expected_path, updated_days)
                for old_fp in old_files:
                    if old_fp != expected_path:
                        old_fp.unlink(missing_ok=True)

        print(f"FILL [{src_name} -> {safe_name}]: {days_created} giorni creati, {days_updated} aggiornati.")


async def process_fill_folder(client, sem, channels=None):
    """Rileva la cartella fill (JSON locali e link in source.txt), fa il backup dei TXT originali e fonde gli archivi."""
    if not FILL_DIR.exists() or not FILL_DIR.is_dir():
        return

    json_files = sorted(f for f in FILL_DIR.iterdir() if f.is_file() and f.suffix.lower() == ".json")
    source_urls = _read_fill_source_urls(FILL_DIR / FILL_SOURCE_FILENAME)
    if not json_files and not source_urls:
        return

    fill_targets = []

    for json_path in json_files:
        try:
            data = json.loads(json_path.read_text(encoding="utf-8"))
        except (OSError, ValueError) as e:
            print(f"ERR FILL: impossibile leggere {json_path.name} ({e})")
            continue

        days_text = _build_fill_days(data)
        if not days_text:
            print(f"FILL: nessun programma valido in {json_path.name}, salto.")
            continue

        safe_name = _resolve_fill_channel_name(
            channel_name=data.get("channel_name") if isinstance(data, dict) else None,
            channel_tag=data.get("channel_tag") if isinstance(data, dict) else None,
            stem=json_path.stem,
            channels=channels,
        )
        if _is_alternative_source_name(safe_name):
            print(f"FILL: '{json_path.name}' punta a fonte alternativa ({safe_name}), ignorato.")
            continue

        fill_targets.append((json_path.name, safe_name, days_text))

    if source_urls:
        print(f"FILL: scaricamento di {len(source_urls)} file da '{FILL_DIR / FILL_SOURCE_FILENAME}'...")
        url_results = await asyncio.gather(*(_fetch_fill_json_url(client, sem, u) for u in source_urls))
        for url, data, err in url_results:
            if err or data is None:
                print(f"ERR FILL [{url}]: download fallito ({err})")
                continue

            days_text = _build_fill_days(data)
            if not days_text:
                print(f"FILL [{url}]: nessun programma valido, salto.")
                continue

            ch_name = data.get("channel_name") if isinstance(data, dict) else None
            ch_tag = data.get("channel_tag") if isinstance(data, dict) else None
            url_stem = Path(unquote(urlparse(url).path)).stem
            safe_name = _resolve_fill_channel_name(
                channel_name=ch_name,
                channel_tag=ch_tag,
                stem=None if (ch_name or ch_tag) else url_stem,
                channels=channels,
            )
            if _is_alternative_source_name(safe_name):
                print(f"FILL [{url}]: punta a fonte alternativa ({safe_name}), ignorato.")
                continue

            label = Path(unquote(urlparse(url).path)).name or url
            fill_targets.append((label, safe_name, days_text))

    await asyncio.to_thread(_merge_fill_targets, fill_targets)


# --- UNIONE CANALI (MERGE) ---

def _resolve_merge_channel_name(raw_name, channels=None):
    safe = sanitize_filename(raw_name)
    if (OUTPUT_DIR / safe).is_dir():
        return safe
    if OUTPUT_DIR.exists():
        for d in sorted(OUTPUT_DIR.iterdir()):
            if d.is_dir() and d.name.casefold() == safe.casefold():
                return d.name
    for ch in (channels or []):
        ch_safe = sanitize_filename(ch['name'])
        if ch_safe.casefold() == safe.casefold():
            return ch_safe
    return safe


def _load_channel_blocks(folder):
    """Carica i giorni presenti nei file TXT della cartella canale."""
    days = {}
    single_block_files_by_key = {}
    all_txt_files = []
    if not folder.exists() or not folder.is_dir():
        return days, single_block_files_by_key, all_txt_files

    for fp in sorted(folder.iterdir()):
        if not fp.is_file() or fp.suffix != '.txt':
            continue
        all_txt_files.append(fp)
        if BLOCK_FILE_REGEX.match(fp.name):
            parsed = parse_block_file(fp.read_text(encoding='utf-8'))
            keys_in_fp = set()
            for date_str, content in parsed.items():
                try:
                    bk = get_day_block_key(date_str)
                except ValueError:
                    continue
                days[date_str] = content
                keys_in_fp.add(bk)
            if len(keys_in_fp) == 1:
                bk = next(iter(keys_in_fp))
                single_block_files_by_key.setdefault(bk, []).append(fp)
        elif SINGLE_DAY_FILE_REGEX.match(fp.name):
            date_str = fp.name[:10]
            try:
                get_day_block_key(date_str)
            except ValueError:
                continue
            content = OLD_DAY_HEADER_REGEX.sub('', fp.read_text(encoding='utf-8')).strip()
            days[date_str] = content

    return days, single_block_files_by_key, all_txt_files


def _backup_channel_folder_for_merge(src_folder, safe_name, backup_session_dir):
    """Crea una copia di backup separata della cartella canale prima del merge."""
    if not src_folder.exists() or not src_folder.is_dir():
        return 0
    all_files = [p for p in src_folder.rglob('*') if p.is_file()]
    if not all_files:
        return 0
    target_backup_dir = backup_session_dir / safe_name
    shutil.copytree(src_folder, target_backup_dir, dirs_exist_ok=True)
    return len(all_files)


def merge_configured_channels(channels=None):
    """Unisce le coppie configurate in MERGE_CHANNELS dopo backup separato di entrambe le cartelle."""
    pairs = _get_merge_pairs()
    if not pairs:
        return

    stamp = datetime.now(ROME_TZ).strftime("%Y%m%d_%H%M%S")
    backup_session_dir = BACKUP_DIR / f"{stamp}_merge"
    suffix = 1
    while backup_session_dir.exists():
        backup_session_dir = BACKUP_DIR / f"{stamp}_merge_{suffix}"
        suffix += 1
    backup_initialized = False
    backed_up_channels = set()

    for raw_ch1, raw_ch2 in pairs:
        safe_ch1 = _resolve_merge_channel_name(raw_ch1, channels)
        safe_ch2 = _resolve_merge_channel_name(raw_ch2, channels)

        if safe_ch1.casefold() == safe_ch2.casefold():
            print(f"AVVISO MERGE: impossibile unire '{safe_ch2}' con se stesso, salto.")
            continue

        folder1 = OUTPUT_DIR / safe_ch1
        folder2 = OUTPUT_DIR / safe_ch2

        if not folder2.exists() or not folder2.is_dir():
            continue

        ch2_days, _, ch2_files = _load_channel_blocks(folder2)
        if not ch2_files:
            if any(folder2.rglob('*')):
                print(f"MERGE [{safe_ch2} -> {safe_ch1}]: nessun file .txt in '{safe_ch2}', salto.")
            continue

        ch1_days, ch1_files_by_key, _ = _load_channel_blocks(folder1)

        ch1_event_dates = [d for d, txt in ch1_days.items() if analyze_schedule_text(txt)]
        if not ch1_event_dates:
            ch1_event_dates = [d for d, txt in ch1_days.items() if txt.strip()]
        ch1_first_date = min(ch1_event_dates) if ch1_event_dates else None

        ch2_event_dates = [d for d, txt in ch2_days.items() if analyze_schedule_text(txt)]
        if not ch2_event_dates:
            ch2_event_dates = [d for d, txt in ch2_days.items() if txt.strip()]
        ch2_last_date = max(ch2_event_dates) if ch2_event_dates else None

        if not backup_initialized:
            backup_session_dir.mkdir(parents=True, exist_ok=True)
            backup_initialized = True

        if safe_ch1 not in backed_up_channels:
            c1 = _backup_channel_folder_for_merge(folder1, safe_ch1, backup_session_dir)
            backed_up_channels.add(safe_ch1)
            if c1 > 0:
                print(f"BACKUP MERGE: salvati {c1} file per '{safe_ch1}' in '{backup_session_dir / safe_ch1}'.")

        if safe_ch2 not in backed_up_channels:
            c2 = _backup_channel_folder_for_merge(folder2, safe_ch2, backup_session_dir)
            backed_up_channels.add(safe_ch2)
            if c2 > 0:
                print(f"BACKUP MERGE: salvati {c2} file per '{safe_ch2}' in '{backup_session_dir / safe_ch2}'.")

        merged_count = 0
        discarded_count = 0
        modified_block_keys = set()

        for date_str, content in ch2_days.items():
            if ch1_first_date is not None and date_str >= ch1_first_date:
                discarded_count += 1
                continue
            if not content.strip():
                continue
            existing_content = ch1_days.get(date_str, "")
            if not existing_content or not analyze_schedule_text(existing_content):
                ch1_days[date_str] = content
                modified_block_keys.add(get_day_block_key(date_str))
                merged_count += 1

        if modified_block_keys:
            ch1_by_key = {}
            for d_str, d_content in ch1_days.items():
                ch1_by_key.setdefault(get_day_block_key(d_str), {})[d_str] = d_content

            folder1.mkdir(parents=True, exist_ok=True)
            for bk in sorted(modified_block_keys):
                block_days = ch1_by_key[bk]
                new_file_path = folder1 / get_block_filename_from_dates(block_days.keys())
                save_block_file(new_file_path, block_days)
                for old_fp in ch1_files_by_key.get(bk, ()):
                    if old_fp != new_file_path:
                        old_fp.unlink(missing_ok=True)

        shutil.rmtree(folder2)
        print(
            f"MERGE [{safe_ch2} -> {safe_ch1}]: "
            f"primo evento {safe_ch1}={ch1_first_date or 'N/D'}, "
            f"ultimo evento {safe_ch2}={ch2_last_date or 'N/D'} | "
            f"{merged_count} giorni uniti, {discarded_count} scartati, cartella '{safe_ch2}' rimossa."
        )


# --- MIGRAZIONE E RIORGANIZZAZIONE ARCHIVIO ---

def compact_old_files():
    """
    Riorganizza l'archivio eliminando le sottocartelle Anno/Mese e i vecchi file.
    Inoltre, se si cambia BLOCK_DAYS o i nomi dei file non corrispondono ai giorni presenti,
    ripartiziona e rinomina automaticamente i file a blocchi sotto Archivio/Canale/.
    """
    print("Verifica e riorganizzazione della struttura dell'archivio...")
    files_migrated = 0
    pending_blocks = {}
    valid_files = {}
    files_to_remove = set()

    for root, _, files in os.walk(OUTPUT_DIR, topdown=False):
        root_path = Path(root)
        rel_path = root_path.relative_to(OUTPUT_DIR)
        if rel_path == Path("."):
            continue

        parts = rel_path.parts
        channel_name = parts[0]
        is_nested = len(parts) > 1

        for file in files:
            if not file.endswith('.txt'):
                continue

            file_path = root_path / file

            # Caso 1: Vecchio file singolo (es. 2025-07-08.txt)
            if SINGLE_DAY_FILE_REGEX.match(file):
                date_str = file[:10]
                try:
                    bk = get_day_block_key(date_str)
                except ValueError:
                    continue

                content = file_path.read_text(encoding='utf-8')
                content = OLD_DAY_HEADER_REGEX.sub('', content).strip()

                pending_blocks.setdefault((channel_name, bk), {})[date_str] = content
                files_to_remove.add(file_path)
                files_migrated += 1

            # Caso 2: Qualsiasi file a blocchi (es. 2025-07-01_to_2025-07-14.txt)
            elif BLOCK_FILE_REGEX.match(file):
                file_content = file_path.read_text(encoding='utf-8')
                incoming_days = parse_block_file(file_content)
                valid_days = {}
                keys_in_file = set()
                for d_str, d_content in incoming_days.items():
                    try:
                        bk = get_day_block_key(d_str)
                    except ValueError:
                        continue
                    valid_days[d_str] = d_content
                    keys_in_file.add(bk)

                if not valid_days:
                    files_to_remove.add(file_path)
                    continue

                expected_name = get_block_filename_from_dates(valid_days.keys())
                if is_nested or len(keys_in_file) > 1 or file != expected_name:
                    for d_str, d_content in valid_days.items():
                        bk = get_day_block_key(d_str)
                        pending_blocks.setdefault((channel_name, bk), {})[d_str] = d_content
                    files_to_remove.add(file_path)
                    files_migrated += 1
                else:
                    bk = next(iter(keys_in_file))
                    valid_files.setdefault((channel_name, bk), []).append((file_path, valid_days))

    all_keys = set(pending_blocks.keys()) | {
        k for k, v in valid_files.items() if len(v) > 1
    }
    for key in all_keys:
        channel_name, _ = key
        target_folder = OUTPUT_DIR / channel_name
        merged_days = {}

        for old_fp, existing_days in valid_files.get(key, []):
            merged_days.update(existing_days)
            files_to_remove.add(old_fp)

        if key in pending_blocks:
            merged_days.update(pending_blocks[key])

        if merged_days:
            target_file = target_folder / get_block_filename_from_dates(merged_days.keys())
            save_block_file(target_file, merged_days)
            files_to_remove.discard(target_file)
            if len(valid_files.get(key, [])) > 1 and key not in pending_blocks:
                files_migrated += len(valid_files[key]) - 1

    for file_path in files_to_remove:
        try:
            file_path.unlink(missing_ok=True)
        except OSError as e:
            print(f"Avviso: impossibile rimuovere {file_path}: {e}")

    for root, _, _ in os.walk(OUTPUT_DIR, topdown=False):
        root_path = Path(root)
        if root_path == OUTPUT_DIR:
            continue
        try:
            if not any(root_path.iterdir()):
                root_path.rmdir()
        except OSError:
            pass

    if files_migrated > 0:
        print(f"Struttura semplificata. Spostati e ripartizionati {files_migrated} file.")


# --- UTILITY CORE E AGGIORNAMENTO INTELLIGENTE ---

async def get_channels_list(client):
    print(f"Scarico la lista canali da: {CHANNELS_JS_URL}")
    try:
        resp = None
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.get(CHANNELS_JS_URL, timeout=15.0)
                resp.raise_for_status()
                break
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                    raise
            except httpx.RequestError:
                if attempt == MAX_RETRIES - 1:
                    raise
            await asyncio.sleep(1.0 * (2 ** attempt))

        content = resp.text
        channels = []

        for match in JS_OBJECT_REGEX.finditer(content):
            block = match.group(1)

            def extract(key):
                m = JS_FIELD_REGEXES[key].search(block)
                return m.group(1) if m else None

            name = extract("name")
            site_id = extract("site_id")
            alt = extract("alt")
            chn_match = JS_CHN_REGEX.search(block)
            chn = int(chn_match.group(1)) if chn_match else None

            if name and site_id:
                channels.append({"name": name, "site_id": site_id, "json_suffix": "", "chn": chn})
                if alt == "Y":
                    channels.append({
                        "name": f"{name} (Fonte alternativa)",
                        "site_id": site_id,
                        "json_suffix": "ALT",
                        "chn": chn,
                    })

        print(f"Trovati {len(channels)} canali nel file JS.")
        return channels
    except (httpx.HTTPError, ValueError) as e:
        print(f"Errore critico durante l'analisi del file canali: {e}")
        return []


def get_synopsis(p):
    return p.get('eventSynopsis') or p.get('description') or p.get('synopsis') or ''


def get_best_title(program):
    main_title = program.get('eventTitle') or program.get('title') or ''
    epg_title = program.get('epgEventTitle') or ''
    content_obj = program.get('content', {})
    content_title = content_obj.get('contentTitle') if isinstance(content_obj, dict) else ''

    candidates = [t for t in [epg_title, content_title, main_title] if t]
    sky_format_title = next((t for t in candidates if SKY_REGEX.search(t)), None)

    if sky_format_title:
        return sky_format_title

    best = main_title
    for c in candidates:
        if len(c) > len(best):
            best = c
    return best if best else "Titolo sconosciuto"


def format_time(iso_date_str):
    try:
        if iso_date_str.endswith('Z'):
            iso_date_str = iso_date_str[:-1] + '+00:00'
        dt = datetime.fromisoformat(iso_date_str)
        if dt.tzinfo is not None:
            dt = dt.astimezone(ROME_TZ)
        return dt.strftime('%H:%M')
    except (ValueError, TypeError, AttributeError):
        return "??"


def analyze_schedule_text(text):
    blocks = text.split('-' * 50)
    events = []
    for block in blocks:
        lines = [l.strip() for l in block.strip().split('\n') if l.strip()]
        t_line = next((l for l in lines if EVENT_TIME_REGEX.match(l)), None)
        if t_line:
            events.append({'title_line': t_line, 'has_synopsis': len(lines) > lines.index(t_line) + 1})
    return events


def should_update(old_text, new_text):
    if old_text == new_text:
        return False
    old_e, new_e = analyze_schedule_text(old_text), analyze_schedule_text(new_text)
    if not old_e or len(new_e) > len(old_e):
        return True
    if len(new_e) < len(old_e):
        return False
    if [e['title_line'] for e in old_e] != [e['title_line'] for e in new_e]:
        return True
    old_syn = sum(1 for e in old_e if e['has_synopsis'])
    new_syn = sum(1 for e in new_e if e['has_synopsis'])
    return new_syn >= old_syn


# ------------------------------------------------

def _save_channel_data(safe_name, data):
    if not data or 'events_by_date' not in data:
        return f"ERR: {safe_name} (Dati non disponibili)"

    try:
        blocks_data = {}  # block_key -> { date_str: new_content }
        days_updated = 0
        days_created = 0

        folder = OUTPUT_DIR / safe_name

        # Data di riferimento odierna per calcolare i 20 giorni di limite
        today = datetime.now(ROME_TZ).date()

        # 1. Genera il testo giornaliero raggruppando per blocco di giorni
        for date_str, programs in data['events_by_date'].items():
            try:
                block_key = get_day_block_key(date_str)
            except (ValueError, TypeError):
                continue

            programs.sort(key=lambda x: x.get('starttime') or x.get('start') or '')
            lines = []
            for prog in programs:
                start = prog.get('starttime') or prog.get('start')
                end = prog.get('endtime') or prog.get('end')
                if not start or not end:
                    continue
                lines.append(f"{format_time(start)} - {format_time(end)} - {get_best_title(prog)}")
                syn = get_synopsis(prog)
                if syn:
                    lines.append(syn)
                lines.append("-" * 50)

            day_text = "\n".join(lines)
            blocks_data.setdefault(block_key, {})[date_str] = day_text

        existing_files_by_key = _map_block_files_by_key(folder)

        # 2. Aggiorna in modo intelligente i file a blocchi esistenti (con blocco dei 20 giorni)
        for block_key, days_dict in blocks_data.items():
            folder.mkdir(parents=True, exist_ok=True)
            matching_files = existing_files_by_key.get(block_key, [])

            existing_days = {}
            single_block_old_files = []
            for fp in matching_files:
                try:
                    k_s = get_day_block_key(fp.name[:10])
                    k_e = get_day_block_key(fp.name[14:24])
                except ValueError:
                    k_s = k_e = None
                for d_str, content in parse_block_file(fp.read_text(encoding='utf-8')).items():
                    try:
                        if get_day_block_key(d_str) == block_key:
                            existing_days[d_str] = content
                    except ValueError:
                        continue
                if k_s == k_e == block_key:
                    single_block_old_files.append(fp)

            file_changed = False
            for date_str, new_day_text in days_dict.items():
                try:
                    date_obj = datetime.strptime(date_str, "%Y-%m-%d").date()
                    is_old_day = (today - date_obj).days > 20
                except (ValueError, TypeError):
                    is_old_day = False

                if date_str not in existing_days:
                    # Se il giorno non esiste ancora sull'archivio, lo scrive (per evitare buchi)
                    existing_days[date_str] = new_day_text
                    file_changed = True
                    days_created += 1
                else:
                    # Se il giorno esiste ed è più vecchio di 20 giorni, lo ignora (rimane così com'è)
                    if is_old_day:
                        continue

                    # Altrimenti, verifica la presenza di aggiornamenti validi
                    if should_update(existing_days[date_str], new_day_text):
                        existing_days[date_str] = new_day_text
                        file_changed = True
                        days_updated += 1

            if existing_days:
                expected_path = folder / get_block_filename_from_dates(existing_days.keys())
                needs_rename = len(single_block_old_files) != 1 or single_block_old_files[0] != expected_path
                if file_changed or needs_rename:
                    save_block_file(expected_path, existing_days)
                    for old_fp in single_block_old_files:
                        if old_fp != expected_path:
                            old_fp.unlink(missing_ok=True)

        return f"OK: {safe_name} ({days_created} giorni creati, {days_updated} aggiornati)"
    except (OSError, ValueError, TypeError, KeyError) as e:
        return f"ERR: {safe_name} ({e})"


async def process_channel(client, sem, channel):
    site_id, suffix, raw_name = channel['site_id'], channel['json_suffix'], channel['name']
    safe_name = sanitize_filename(raw_name)
    json_url = f"{BASE_GUIDES_URL}{site_id}{suffix}.json"

    data = None
    async with sem:
        for attempt in range(MAX_RETRIES):
            try:
                resp = await client.get(json_url, timeout=10.0)
                if resp.status_code == 404:
                    return f"SKIP: {safe_name}"
                resp.raise_for_status()
                data = resp.json()
                break
            except httpx.HTTPStatusError as e:
                if e.response.status_code not in (429, 500, 502, 503, 504) or attempt == MAX_RETRIES - 1:
                    return f"ERR: {safe_name} (HTTP {e.response.status_code})"
            except (httpx.RequestError, ValueError):
                if attempt == MAX_RETRIES - 1:
                    return f"ERR: {safe_name} (Dati non disponibili)"
            await asyncio.sleep(1.0 * (2 ** attempt))

    if not data or 'events_by_date' not in data:
        return f"ERR: {safe_name} (Dati non disponibili)"

    return await asyncio.to_thread(_save_channel_data, safe_name, data)


def _extract_alt_base_name(channel_name):
    """Restituisce (nome_base, True) se channel_name e' una versione alt, altrimenti (channel_name, False)."""
    match = ALT_CHANNEL_SUFFIX_REGEX.search(channel_name)
    if match:
        base = channel_name[:match.start()].strip()
        if base:
            return base, True
    return channel_name, False


def generate_index_json(channels=None):
    print("Aggiornamento indice...")

    lcn_sort_map_ci = {}
    for idx, ch in enumerate(channels or []):
        if ch.get('json_suffix'):
            continue
        safe_name = sanitize_filename(ch['name'])
        chn = ch.get('chn')
        pos = (chn if chn is not None else float('inf'), idx)
        lcn_sort_map_ci.setdefault(safe_name.casefold(), pos)

    channel_entries = []
    for entry in OUTPUT_DIR.iterdir():
        if entry.is_dir():
            channel_name = entry.name
            txt_files = sorted(
                f.name for f in entry.iterdir()
                if f.is_file() and f.suffix == '.txt'
            )
            if txt_files:
                channel_entries.append((channel_name, txt_files))

    def _sort_key(item):
        channel_name = item[0]
        base_name, is_alt = _extract_alt_base_name(channel_name)
        if is_alt:
            pos = lcn_sort_map_ci.get(base_name.casefold()) or lcn_sort_map_ci.get(channel_name.casefold())
        else:
            pos = lcn_sort_map_ci.get(channel_name.casefold())

        chn_val, idx_val = pos if pos is not None else (float('inf'), float('inf'))
        return (chn_val, idx_val, base_name.casefold(), 1 if is_alt else 0, channel_name.casefold())

    channel_entries.sort(key=_sort_key)

    index = {
        "_meta": {
            "last_saved": datetime.now(ROME_TZ).isoformat()
        }
    }
    for channel_name, txt_files in channel_entries:
        index[channel_name] = txt_files

    atomic_write_text(INDEX_FILENAME, json.dumps(index, ensure_ascii=False, indent=2))


async def main():
    OUTPUT_DIR.mkdir(parents=True, exist_ok=True)

    compact_old_files()

    sem = asyncio.Semaphore(MAX_WORKERS)
    limits = httpx.Limits(max_connections=MAX_WORKERS, max_keepalive_connections=MAX_WORKERS)

    async with httpx.AsyncClient(http2=HAS_H2, limits=limits) as client:
        channels = await get_channels_list(client)
        if not channels:
            return

        await process_fill_folder(client, sem, channels)

        print(f"Elaborazione in corso in modalità async (max {MAX_WORKERS} richieste simultanee)...")
        tasks = [process_channel(client, sem, ch) for ch in channels]
        for coro in asyncio.as_completed(tasks):
            r = await coro
            if "OK" in r and "(0 giorni creati, 0 aggiornati)" not in r:
                print(r)
            elif "ERR" in r:
                print(r)

    await asyncio.to_thread(merge_configured_channels, channels)
    generate_index_json(channels)
    print("Aggiornamento indice completato. Finito.")


if __name__ == "__main__":
    asyncio.run(main())
