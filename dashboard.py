"""
dashboard.py - Local web dashboard served on localhost:8080.
"""

import json
import os
import re
import sqlite3
from http.server import HTTPServer, BaseHTTPRequestHandler
from pathlib import Path
from datetime import datetime

DB_PATH = Path.home() / ".claude" / "usage.db"
PROJECTS_DIR = Path.home() / ".claude" / "projects"
PROJECT_NAMES_FILE = Path.home() / ".claude" / "project-names.json"

# Cache des noms extraits : session_id -> (mtime, (name, source))
_SESSION_NAME_CACHE = {}


def load_project_names_map():
    if not PROJECT_NAMES_FILE.exists():
        return {}
    try:
        with open(PROJECT_NAMES_FILE, "r", encoding="utf-8") as f:
            return json.load(f) or {}
    except (OSError, json.JSONDecodeError):
        return {}


def apply_project_alias(raw):
    if not raw:
        return raw
    mapping = load_project_names_map()
    if raw in mapping:
        return mapping[raw]
    # match préfixe le plus long (key = "a/b/c" → "a/b/c/sub" devient "alias/sub")
    for key in sorted(mapping.keys(), key=len, reverse=True):
        if raw.startswith(key + "/"):
            return mapping[key] + raw[len(key):]
    return raw


# Stopwords FR/EN : verbes d'instruction, pronoms, articles, prépositions
_STOPWORDS = {
    # Verbes d'instruction FR
    "modifie", "modifier", "change", "changer", "fais", "fait", "faire", "essaie",
    "essaye", "essayer", "peux", "peux-tu", "pouvez", "voudrais", "veux", "vois",
    "regarde", "dis", "dis-moi", "explique", "expliquer", "ajoute", "ajouter",
    "crée", "creer", "créer", "écris", "ecrire", "écrire", "corrige", "corriger",
    "refactor", "refactore", "refais", "refaire", "lance", "lancer", "démarre",
    "demarre", "démarrer", "configure", "configurer", "remplace", "remplacer",
    "supprime", "supprimer", "ferme", "fermer", "ouvre", "ouvrir", "rends",
    "rendre", "permets", "permet", "passe", "passer", "garde", "garder",
    "active", "activer", "désactive", "desactive", "vérifie", "verifie",
    "vérifier", "teste", "tester", "implémente", "implemente", "implémenter",
    "lis", "lire", "lit", "lisez", "modifies", "ajoutes", "configures",
    "démarres", "demarres", "regardes", "expliques", "écris", "écrits",
    "essayes", "fais-le", "fais-en", "rends-toi", "exécute", "execute",
    "exécuter", "executer", "lance-toi", "récupère", "recupere", "récupérer",
    "sans", "sauf", "selon", "via",
    # Pseudo-verbes interrogatifs FR
    "es-tu", "est-il", "est-elle", "es-ce", "est-ce", "êtes-vous", "etes-vous",
    "es-ce-que", "est-ce-que", "qu-est-ce", "puis-je", "peux-t-on",
    # Pronoms / articles / déterminants FR
    "je", "tu", "il", "elle", "on", "nous", "vous", "ils", "elles",
    "mes", "mon", "ma", "ton", "ta", "tes", "son", "sa", "ses", "notre",
    "votre", "leur", "leurs", "moi", "toi", "lui", "soi", "nôtre", "vôtre",
    "le", "la", "les", "un", "une", "des", "du", "de", "d", "l", "au", "aux",
    "ce", "cette", "ces", "ça", "cela", "ceci", "celui", "celle",
    # Auxiliaires / être-avoir
    "est", "sont", "ai", "as", "a", "avons", "avez", "ont", "été", "etre",
    "être", "avoir", "vais", "va", "vas", "allons", "allez", "vont", "suis",
    # Prépositions / conjonctions FR
    "pour", "par", "à", "a", "en", "dans", "avec", "sans", "sur", "sous",
    "vers", "chez", "après", "apres", "avant", "pendant", "depuis", "jusqu",
    "dès", "donc", "mais", "ou", "et", "ni", "or", "car", "si", "comme",
    "alors", "puis", "ensuite", "ainsi", "aussi", "très", "tres", "plus",
    "moins", "trop", "peu", "beaucoup", "déjà", "deja", "que", "qui", "quoi",
    "dont", "où", "ou", "quand", "comment", "pourquoi", "même", "meme",
    "n", "ne", "pas", "non", "oui", "y", "tout", "tous", "toute", "toutes",
    "etc", "soit", "sois", "ait", "aie",
    # Stopwords EN
    "the", "a", "an", "and", "or", "but", "of", "in", "on", "at", "to",
    "from", "by", "with", "for", "is", "are", "was", "were", "be", "been",
    "can", "could", "should", "would", "will", "shall", "do", "does", "did",
    "have", "has", "had", "my", "your", "his", "her", "its", "our", "their",
    "this", "that", "these", "those", "i", "you", "he", "she", "it", "we",
    "they", "me", "us", "them",
    # Vides courants
    "ok", "okay", "yes", "no", "oui", "non", "bien", "bon", "bonjour", "salut",
    "merci", "stp", "svp", "please",
}

# Mots génériques peu informatifs (à éviter sauf si rien d'autre).
# Note : "code" exclu volontairement (VS Code, code source, etc. sont des contextes utiles).
_FILLERS = {
    "dossier", "fichier", "projet", "session", "ligne", "lignes",
    "version", "mode", "système", "systeme", "application", "process",
    "thing", "stuff", "truc", "chose", "trucs", "choses",
    "quelque", "quelques", "plusieurs",
    "ici", "ceci", "cela", "celui", "celle",
}


def _extract_keywords(text, max_words):
    raw_tokens = re.findall(r"[A-Za-zÀ-ÿ0-9](?:[A-Za-zÀ-ÿ0-9_\-\.]*[A-Za-zÀ-ÿ0-9])?", text)
    keywords = []
    seen_lower = set()
    fillers_seen = []
    for tok in raw_tokens:
        tok_l = tok.lower()
        if len(tok_l) < 2:
            continue
        if tok_l in _STOPWORDS:
            continue
        if tok_l in seen_lower:
            continue
        if any(tok_l in s or s in tok_l for s in seen_lower):
            continue
        if tok_l in _FILLERS:
            fillers_seen.append(tok)
            continue
        seen_lower.add(tok_l)
        keywords.append(tok)
        if len(keywords) >= max_words:
            break
    # Combler avec fillers si très peu de keywords trouvés
    if len(keywords) < 2:
        for f in fillers_seen:
            if f.lower() in seen_lower:
                continue
            seen_lower.add(f.lower())
            keywords.append(f)
            if len(keywords) >= max_words:
                break
    return keywords


def _smart_summarize(text, max_words=4):
    """Résumé intelligent : filtre stopwords, déduplique, garde mots saillants."""
    text = text.strip()
    if not text:
        return None
    # Titre markdown explicite, on prend la partie après #
    m = re.match(r"^\s*#{1,3}\s+([^\n]+)", text)
    if m:
        candidate = m.group(1).strip().rstrip("# ").strip()
    else:
        # 1re ligne logique
        candidate = text.split("\n", 1)[0].strip()
        # Couper sur ponctuation finale forte
        m2 = re.match(r"^(.+?[\.\?\!:])(?:\s|$)", candidate)
        if m2 and len(m2.group(1)) > 10:
            candidate = m2.group(1).rstrip(".?!:")
    if not candidate:
        return None
    keywords = _extract_keywords(candidate, max_words)
    # Si le résultat est trop pauvre, refaire sur le texte complet sans coupe
    if len(keywords) < 2 and candidate != text:
        keywords = _extract_keywords(text.replace("\n", " "), max_words)
    if not keywords:
        return None
    return " ".join(keywords[:max_words])


def _summarize_prompt(text):
    """Façade conservée pour la chaîne d'extraction. Délègue à _smart_summarize."""
    return _smart_summarize(text, max_words=4)


def _find_session_jsonl(session_id):
    if not PROJECTS_DIR.exists():
        return None
    for sub in PROJECTS_DIR.iterdir():
        if not sub.is_dir():
            continue
        candidate = sub / f"{session_id}.jsonl"
        if candidate.exists():
            return candidate
    return None


def _extract_text_from_message_content(content):
    """Renvoie le texte du 1er bloc 'text' utile, en ignorant les balises système/IDE
    et les tool_results. Supporte les deux formats Claude Code : string ou list."""
    if isinstance(content, str):
        stripped = content.strip()
        if stripped and not stripped.startswith("<"):
            return stripped
        return None
    if isinstance(content, list):
        for block in content:
            if not isinstance(block, dict):
                continue
            if block.get("type") != "text":
                continue
            text = block.get("text") or ""
            stripped = text.strip()
            if stripped and not stripped.startswith("<"):
                return stripped
    return None


def _read_first_user_marker(jsonl_path):
    """Retourne (name, source) où source ∈ {'manual', 'auto', None}.
    'manual' = nom explicite avant ' // ' dans le 1er prompt humain.
    'auto'   = sujet déduit du 1er prompt humain par heuristique."""
    try:
        with open(jsonl_path, "r", encoding="utf-8") as f:
            for line in f:
                try:
                    e = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if e.get("type") != "user":
                    continue
                msg = e.get("message") or {}
                text = _extract_text_from_message_content(msg.get("content"))
                if not text:
                    continue
                if " // " in text:
                    name = text.split(" // ", 1)[0].strip()
                    if name:
                        return (name[:80], "manual")
                summary = _summarize_prompt(text)
                if summary:
                    return (summary, "auto")
                return (None, None)
    except OSError:
        return (None, None)
    return (None, None)


def extract_session_name(session_id):
    """Retourne (name, source)."""
    p = _find_session_jsonl(session_id)
    if not p:
        return (None, None)
    try:
        mtime = p.stat().st_mtime
    except OSError:
        return (None, None)
    cached = _SESSION_NAME_CACHE.get(session_id)
    if cached and cached[0] == mtime:
        return cached[1]
    result = _read_first_user_marker(p)
    _SESSION_NAME_CACHE[session_id] = (mtime, result)
    return result


def get_dashboard_data(db_path=DB_PATH):
    if not db_path.exists():
        return {"error": "Database not found. Run: python cli.py scan"}

    conn = sqlite3.connect(db_path)
    conn.row_factory = sqlite3.Row

    # ── All models (for filter UI) ────────────────────────────────────────────
    model_rows = conn.execute("""
        SELECT COALESCE(model, 'unknown') as model
        FROM turns
        GROUP BY model
        ORDER BY SUM(input_tokens + output_tokens) DESC
    """).fetchall()
    all_models = [r["model"] for r in model_rows]

    # ── Daily per-model-per-project, ALL history (client filters by range) ────
    daily_rows = conn.execute("""
        SELECT
            substr(t.timestamp, 1, 10)        as day,
            COALESCE(t.model, 'unknown')      as model,
            COALESCE(s.project_name, 'unknown') as project,
            SUM(t.input_tokens)               as input,
            SUM(t.output_tokens)              as output,
            SUM(t.cache_read_tokens)          as cache_read,
            SUM(t.cache_creation_tokens)      as cache_creation,
            COUNT(*)                          as turns
        FROM turns t
        LEFT JOIN sessions s ON s.session_id = t.session_id
        GROUP BY day, t.model, s.project_name
        ORDER BY day, t.model
    """).fetchall()

    daily_by_model = [{
        "day":            r["day"],
        "model":          r["model"],
        "project":        apply_project_alias(r["project"]),
        "input":          r["input"] or 0,
        "output":         r["output"] or 0,
        "cache_read":     r["cache_read"] or 0,
        "cache_creation": r["cache_creation"] or 0,
        "turns":          r["turns"] or 0,
    } for r in daily_rows]

    # ── Hourly per-day per-model per-project (client filters by range + TZ + proj) ──
    # Timestamps are ISO8601 UTC (e.g. "2026-04-08T09:30:00Z"); chars 12-13 = hour.
    hourly_rows = conn.execute("""
        SELECT
            substr(t.timestamp, 1, 10)                  as day,
            CAST(substr(t.timestamp, 12, 2) AS INTEGER) as hour,
            COALESCE(t.model, 'unknown')                as model,
            COALESCE(s.project_name, 'unknown')         as project,
            SUM(t.output_tokens)                        as output,
            COUNT(*)                                    as turns
        FROM turns t
        LEFT JOIN sessions s ON s.session_id = t.session_id
        WHERE t.timestamp IS NOT NULL AND length(t.timestamp) >= 13
        GROUP BY day, hour, t.model, s.project_name
        ORDER BY day, hour, t.model
    """).fetchall()

    hourly_by_model = [{
        "day":    r["day"],
        "hour":   r["hour"] if r["hour"] is not None else 0,
        "model":  r["model"],
        "project": apply_project_alias(r["project"]),
        "output": r["output"] or 0,
        "turns":  r["turns"] or 0,
    } for r in hourly_rows]

    # ── All projects (for sidebar filter), classés par volume tokens ──────────
    project_rows = conn.execute("""
        SELECT COALESCE(project_name, 'unknown') as project,
               SUM(total_input_tokens + total_output_tokens) as vol,
               COUNT(*) as sessions
        FROM sessions
        GROUP BY project
        ORDER BY vol DESC
    """).fetchall()
    # Apply alias and dedupe (since alias may collapse multiple raw names)
    proj_agg = {}
    for r in project_rows:
        name = apply_project_alias(r["project"])
        if name not in proj_agg:
            proj_agg[name] = {"project": name, "sessions": 0, "vol": 0}
        proj_agg[name]["sessions"] += r["sessions"] or 0
        proj_agg[name]["vol"] += r["vol"] or 0
    all_projects = sorted(proj_agg.values(), key=lambda p: p["vol"], reverse=True)

    # ── All sessions (client filters by range and model) ──────────────────────
    session_rows = conn.execute("""
        SELECT
            session_id, project_name, first_timestamp, last_timestamp,
            total_input_tokens, total_output_tokens,
            total_cache_read, total_cache_creation, model, turn_count,
            git_branch
        FROM sessions
        ORDER BY last_timestamp DESC
    """).fetchall()

    sessions_all = []
    for r in session_rows:
        try:
            t1 = datetime.fromisoformat(r["first_timestamp"].replace("Z", "+00:00"))
            t2 = datetime.fromisoformat(r["last_timestamp"].replace("Z", "+00:00"))
            duration_min = round((t2 - t1).total_seconds() / 60, 1)
        except Exception:
            duration_min = 0
        name, name_source = extract_session_name(r["session_id"])
        sessions_all.append({
            "session_id":    r["session_id"][:8],
            "name":          name,
            "name_source":   name_source,
            "project":       apply_project_alias(r["project_name"] or "unknown"),
            "branch":        r["git_branch"] or "",
            "last":          (r["last_timestamp"] or "")[:16].replace("T", " "),
            "last_date":     (r["last_timestamp"] or "")[:10],
            "duration_min":  duration_min,
            "model":         r["model"] or "unknown",
            "turns":         r["turn_count"] or 0,
            "input":         r["total_input_tokens"] or 0,
            "output":        r["total_output_tokens"] or 0,
            "cache_read":    r["total_cache_read"] or 0,
            "cache_creation": r["total_cache_creation"] or 0,
        })

    conn.close()

    return {
        "all_models":      all_models,
        "all_projects":    all_projects,
        "daily_by_model":  daily_by_model,
        "hourly_by_model": hourly_by_model,
        "sessions_all":    sessions_all,
        "generated_at":    datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    }


HTML_TEMPLATE = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="UTF-8">
<meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>FEEL'S Claude Usage</title>
<link rel="icon" type="image/png" href="/assets/claude-logo-favicon.png" />
<script src="https://cdn.jsdelivr.net/npm/chart.js@4.4.0/dist/chart.umd.min.js"></script>
<link rel="preconnect" href="https://fonts.googleapis.com">
<link rel="preconnect" href="https://fonts.gstatic.com" crossorigin>
<link href="https://fonts.googleapis.com/css2?family=Hanken+Grotesk:wght@400;500;600;700&family=JetBrains+Mono:wght@400;500&display=swap" rel="stylesheet">
<style>
  /* Palette FEEL'S dark — alignée sur Feel's compta */
  :root {
    --bg: #0a1626;            /* paper dark */
    --card: #122238;          /* surface dark */
    --card-hover: #1c2f4d;    /* navy dark */
    --border: #1f3552;        /* rule dark */
    --border-strong: #2c4666; /* rule-strong dark */
    --text: #f1f5f9;          /* ink dark */
    --muted: #94a3b8;
    --accent: #4a9eff;        /* brand */
    --accent-soft: #1a3656;   /* brand-soft dark */
    --blue: #4a9eff;
    --green: #34d399;         /* pos dark */
    --red: #f87171;           /* neg dark */
    --warn: #fbbf24;
    --bg-gradient-a: rgba(74, 158, 255, 0.10);
    --bg-gradient-b: rgba(74, 158, 255, 0.04);
    color-scheme: dark;
  }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body {
    background:
      radial-gradient(1200px 600px at 100% -10%, var(--bg-gradient-a), transparent 60%),
      radial-gradient(900px 500px at -10% 110%, var(--bg-gradient-b), transparent 60%),
      var(--bg);
    background-attachment: fixed;
    color: var(--text);
    font-family: "Hanken Grotesk", "Inter", -apple-system, BlinkMacSystemFont, 'Segoe UI', sans-serif;
    font-feature-settings: "cv02", "cv03", "cv04", "cv11", "ss01";
    font-size: 14px;
    -webkit-font-smoothing: antialiased;
  }

  /* Layout app : sidebar gauche + main droit */
  .app { display: grid; grid-template-columns: 240px 1fr; min-height: 100vh; }

  /* Sidebar (style Feel's compta) */
  .sidebar { background: var(--card); border-right: 1px solid var(--border); display: flex; flex-direction: column; position: sticky; top: 0; height: 100vh; overflow-y: auto; }
  .sidebar-brand { padding: 20px 18px 18px; border-bottom: 1px solid var(--border); display: flex; flex-direction: column; align-items: flex-start; gap: 10px; }
  .sidebar-brand .brand-logo { height: 28px; width: auto; max-width: 100%; user-select: none; display: block; }
  .sidebar-brand .brand-product { display: flex; align-items: center; gap: 8px; }
  .sidebar-brand .brand-product-name { font-size: 13px; font-weight: 700; text-transform: uppercase; letter-spacing: 0.22em; color: var(--text); }
  .sidebar-brand .brand-product-icon { width: 32px; height: 32px; margin-left: -4px; user-select: none; }
  .sidebar-nav { padding: 14px 12px; flex: 1; display: flex; flex-direction: column; gap: 14px; min-height: 0; overflow: hidden; }
  .sidebar-nav > div { display: flex; flex-direction: column; min-height: 0; flex: 1; }
  .nav-section-title-row { display: flex; align-items: center; justify-content: space-between; padding: 0 10px; margin-bottom: 6px; gap: 6px; }
  .nav-section-title { color: var(--muted); font-size: 10px; text-transform: uppercase; letter-spacing: 0.12em; font-weight: 600; opacity: 0.85; }
  .nav-search { background: var(--bg); color: var(--text); border: 1px solid var(--border); border-radius: 6px; padding: 4px 8px; font-size: 11px; width: 110px; outline: none; font-family: inherit; transition: border-color 0.15s; }
  .nav-search:focus { border-color: var(--accent); }
  .nav-search::placeholder { color: var(--muted); }
  #project-list { display: flex; flex-direction: column; gap: 1px; overflow-y: auto; flex: 1; padding-right: 2px; min-height: 0; }
  .nav-link { display: flex; align-items: center; justify-content: space-between; gap: 8px; color: var(--text); padding: 7px 12px; border-radius: 8px; font-size: 13px; font-weight: 500; text-decoration: none; transition: background 0.12s, color 0.12s; cursor: pointer; }
  .nav-link:hover { background: rgba(74,158,255,0.07); }
  .nav-link.active { background: var(--accent); color: #0a1626; font-weight: 600; }
  .nav-link.active:hover { background: var(--accent); }
  .project-link.hidden { display: none; }
  .project-name { min-width: 0; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; }
  .project-count { font-size: 10px; color: var(--muted); font-family: "JetBrains Mono", ui-monospace, monospace; flex-shrink: 0; opacity: 0.8; }
  .nav-link.active .project-count { color: #0a1626; opacity: 0.7; }
  .sidebar-footer { padding: 12px 18px 18px; border-top: 1px solid var(--border); display: flex; flex-direction: column; gap: 8px; }
  .sidebar-footer .meta { color: var(--muted); font-size: 11px; line-height: 1.5; }
  .icon-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 7px 12px; border-radius: 8px; cursor: pointer; font-size: 12px; font-family: inherit; display: inline-flex; align-items: center; justify-content: center; gap: 6px; transition: color 0.15s, border-color 0.15s, background 0.15s; }
  .icon-btn:hover { color: var(--text); border-color: var(--accent); background: rgba(74,158,255,0.05); }
  .icon-btn:disabled { opacity: 0.5; cursor: not-allowed; }

  /* Main content */
  .main { min-width: 0; display: flex; flex-direction: column; }

  /* Filter pill bar (style Feel's compta — pilules + état actif brand) */
  .filter-bar { display: flex; align-items: center; gap: 12px; padding: 18px 28px; border-bottom: 1px solid var(--border); background: var(--card); flex-wrap: wrap; position: sticky; top: 0; z-index: 20; backdrop-filter: blur(6px); }
  .filter-group { display: flex; align-items: center; gap: 6px; flex-wrap: wrap; }
  .filter-label { font-size: 11px; font-weight: 600; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); white-space: nowrap; }
  .filter-sep { width: 1px; height: 24px; background: var(--border); flex-shrink: 0; margin: 0 2px; }
  .pill { background: var(--card); color: var(--text); border: 1px solid var(--border); padding: 6px 14px; border-radius: 8px; font-size: 12px; font-weight: 500; cursor: pointer; transition: background 0.15s, color 0.15s, border-color 0.15s; font-family: inherit; white-space: nowrap; }
  .pill:hover { background: rgba(74,158,255,0.08); border-color: var(--border-strong); }
  .pill.active { background: var(--accent); color: #0a1626; border-color: var(--accent); font-weight: 600; }
  .pill.active:hover { background: var(--accent); }
  #model-checkboxes { display: flex; flex-wrap: wrap; gap: 6px; }
  .model-cb-label { display: flex; align-items: center; gap: 5px; padding: 5px 12px; border-radius: 8px; border: 1px solid var(--border); cursor: pointer; font-size: 12px; color: var(--text); transition: border-color 0.15s, color 0.15s, background 0.15s; user-select: none; font-weight: 500; }
  .model-cb-label:hover { background: rgba(74,158,255,0.08); border-color: var(--border-strong); }
  .model-cb-label.checked { background: var(--accent); border-color: var(--accent); color: #0a1626; font-weight: 600; }
  .model-cb-label input { display: none; }
  .filter-btn { padding: 5px 10px; border-radius: 6px; border: 1px solid var(--border); background: transparent; color: var(--muted); font-size: 11px; cursor: pointer; white-space: nowrap; font-family: inherit; transition: color 0.15s, border-color 0.15s; }
  .filter-btn:hover { border-color: var(--accent); color: var(--text); }

  .container { max-width: 1400px; margin: 0 auto; padding: 24px 28px; width: 100%; }
  .stats-row { display: grid; grid-template-columns: repeat(auto-fit, minmax(160px, 1fr)); gap: 16px; margin-bottom: 24px; }
  .stat-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 16px; box-shadow: 0 1px 2px rgba(0,0,0,0.2); }
  .stat-card .label { color: var(--muted); font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 6px; font-weight: 500; }
  .stat-card .value { font-size: 26px; font-weight: 600; letter-spacing: -0.01em; font-feature-settings: "tnum"; }
  .stat-card .sub { color: var(--muted); font-size: 11px; margin-top: 4px; }

  .charts-grid { display: grid; grid-template-columns: 1fr 1fr; gap: 16px; margin-bottom: 24px; }
  .chart-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; box-shadow: 0 1px 2px rgba(0,0,0,0.2); }
  .chart-card.wide { grid-column: 1 / -1; }
  .chart-card h2 { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 16px; }
  .chart-wrap { position: relative; height: 240px; }
  .chart-wrap.tall { height: 300px; }
  .chart-header { display: flex; justify-content: space-between; align-items: center; flex-wrap: wrap; gap: 10px; margin-bottom: 16px; }
  .chart-header h2 { margin-bottom: 0; }
  .chart-header-right { display: flex; align-items: center; gap: 10px; flex-wrap: wrap; }
  .chart-day-count { font-size: 11px; color: var(--muted); }
  .tz-group { display: flex; border: 1px solid var(--border); border-radius: 6px; overflow: hidden; }
  .tz-btn { padding: 3px 10px; background: transparent; border: none; border-right: 1px solid var(--border); color: var(--muted); font-size: 11px; cursor: pointer; transition: background 0.15s, color 0.15s; text-transform: uppercase; letter-spacing: 0.08em; font-weight: 600; font-family: inherit; }
  .tz-btn:last-child { border-right: none; }
  .tz-btn:hover { background: rgba(74,158,255,0.06); color: var(--text); }
  .tz-btn.active { background: var(--accent-soft); color: var(--accent); }
  .peak-legend { display: inline-flex; align-items: center; gap: 5px; font-size: 11px; color: var(--muted); }
  .peak-swatch { width: 10px; height: 10px; background: rgba(248,113,113,0.8); border-radius: 2px; display: inline-block; }

  table { width: 100%; border-collapse: collapse; }
  th { text-align: left; padding: 8px 12px; font-size: 11px; text-transform: uppercase; letter-spacing: 0.08em; color: var(--muted); border-bottom: 1px solid var(--border); white-space: nowrap; font-weight: 600; }
  th.sortable { cursor: pointer; user-select: none; }
  th.sortable:hover { color: var(--text); }
  .sort-icon { font-size: 9px; opacity: 0.8; }
  td { padding: 10px 12px; border-bottom: 1px solid var(--border); font-size: 13px; }
  tr:last-child td { border-bottom: none; }
  tr:hover td { background: rgba(74,158,255,0.05); }
  .model-tag { display: inline-block; padding: 2px 7px; border-radius: 4px; font-size: 11px; background: var(--accent-soft); color: var(--blue); }
  .cost { color: var(--green); font-family: "JetBrains Mono", ui-monospace, monospace; }
  .cost-na { color: var(--muted); font-family: "JetBrains Mono", ui-monospace, monospace; font-size: 11px; }
  .num { font-family: "JetBrains Mono", ui-monospace, monospace; font-feature-settings: "tnum"; }
  .muted { color: var(--muted); }
  .section-title { font-size: 13px; font-weight: 600; color: var(--muted); text-transform: uppercase; letter-spacing: 0.08em; margin-bottom: 12px; }
  .section-header { display: flex; justify-content: space-between; align-items: center; margin-bottom: 12px; }
  .section-header .section-title { margin-bottom: 0; }
  .export-btn { background: var(--card); border: 1px solid var(--border); color: var(--muted); padding: 3px 10px; border-radius: 5px; cursor: pointer; font-size: 11px; font-family: inherit; }
  .export-btn:hover { color: var(--text); border-color: var(--accent); }
  .table-card { background: var(--card); border: 1px solid var(--border); border-radius: 12px; padding: 20px; margin-bottom: 24px; overflow-x: auto; box-shadow: 0 1px 2px rgba(0,0,0,0.2); }

  footer { border-top: 1px solid var(--border); padding: 20px 24px; margin-top: 8px; }
  .footer-content { max-width: 1400px; margin: 0 auto; }
  .footer-content p { color: var(--muted); font-size: 12px; line-height: 1.7; margin-bottom: 4px; }
  .footer-content p:last-child { margin-bottom: 0; }
  .footer-content a { color: var(--blue); text-decoration: none; }
  .footer-content a:hover { text-decoration: underline; }

  /* Scroll anchors : éviter que la sticky filter-bar masque le haut */
  [id^="section-"] { scroll-margin-top: 96px; }

  @media (max-width: 900px) {
    .app { grid-template-columns: 1fr; }
    .sidebar { position: relative; height: auto; max-height: none; }
    .sidebar-nav { flex-direction: row; flex-wrap: wrap; gap: 8px; }
    .sidebar-nav > div { flex: 1; min-width: 180px; }
  }
  @media (max-width: 768px) { .charts-grid { grid-template-columns: 1fr; } .chart-card.wide { grid-column: 1; } }
</style>
</head>
<body>
<div class="app">
  <aside class="sidebar">
    <div class="sidebar-brand">
      <img src="/assets/feels-logo-light.png" alt="FEEL'S" class="brand-logo" draggable="false">
      <div class="brand-product">
        <span class="brand-product-name">Claude Usage</span>
        <img src="/assets/claude-logo-favicon.png" alt="" class="brand-product-icon" draggable="false">
      </div>
    </div>
    <nav class="sidebar-nav">
      <div>
        <div class="nav-section-title-row">
          <span class="nav-section-title">Projets</span>
          <input id="project-search" class="nav-search" type="search" placeholder="Filtrer…" oninput="filterProjectList(this.value)">
        </div>
        <div id="project-list">
          <a class="nav-link project-link active" data-project="" onclick="setProjectFilter(this, '')">
            <span class="project-name">Tous les projets</span>
            <span class="project-count" id="project-count-all">0</span>
          </a>
        </div>
      </div>
    </nav>
    <div class="sidebar-footer">
      <div class="meta" id="meta">Chargement…</div>
      <button id="rescan-btn" class="icon-btn" onclick="triggerRescan()" title="Reconstruit la base en re-scannant tous les fichiers JSONL.">&#x21bb; Rescanner</button>
    </div>
  </aside>

  <main class="main">
    <div class="filter-bar">
      <div class="filter-group">
        <span class="filter-label">Période</span>
        <button class="pill" data-range="today" onclick="setRange('today')">Aujourd'hui</button>
        <button class="pill" data-range="week" onclick="setRange('week')">Cette semaine</button>
        <button class="pill" data-range="month" onclick="setRange('month')">Ce mois</button>
        <button class="pill" data-range="prev-month" onclick="setRange('prev-month')">Mois préc.</button>
        <button class="pill" data-range="7d"  onclick="setRange('7d')">7j</button>
        <button class="pill" data-range="30d" onclick="setRange('30d')">30j</button>
        <button class="pill" data-range="90d" onclick="setRange('90d')">90j</button>
        <button class="pill" data-range="all" onclick="setRange('all')">Tout</button>
      </div>
      <div class="filter-sep"></div>
      <div class="filter-group">
        <span class="filter-label">Modèles</span>
        <div id="model-checkboxes"></div>
        <button class="filter-btn" onclick="selectAllModels()">Tous</button>
        <button class="filter-btn" onclick="clearAllModels()">Aucun</button>
      </div>
    </div>

<div class="container">
  <div class="stats-row" id="stats-row" data-section="section-overview"></div>
  <div class="charts-grid">
    <div class="chart-card wide" id="section-daily">
      <h2 id="daily-chart-title">Tokens par jour</h2>
      <div class="chart-wrap tall"><canvas id="chart-daily"></canvas></div>
    </div>
    <div class="chart-card wide" id="section-hourly">
      <div class="chart-header">
        <h2 id="hourly-chart-title">Distribution horaire moyenne</h2>
        <div class="chart-header-right">
          <span class="peak-legend" title="Lun-Ven 05:00-11:00 PT, fenêtre de bridage Anthropic aux heures de pointe"><span class="peak-swatch"></span>Heures de pointe (PT)</span>
          <span class="chart-day-count" id="hourly-day-count"></span>
          <div class="tz-group">
            <button class="tz-btn" data-tz="local" onclick="setHourlyTZ('local')">Local</button>
            <button class="tz-btn" data-tz="utc"   onclick="setHourlyTZ('utc')">UTC</button>
          </div>
        </div>
      </div>
      <div class="chart-wrap"><canvas id="chart-hourly"></canvas></div>
    </div>
    <div class="chart-card" id="section-models">
      <h2>Par modèle</h2>
      <div class="chart-wrap"><canvas id="chart-model"></canvas></div>
    </div>
    <div class="chart-card" id="section-projects">
      <h2>Top projets par tokens</h2>
      <div class="chart-wrap"><canvas id="chart-project"></canvas></div>
    </div>
  </div>
  <div class="table-card" id="section-cost-models">
    <div class="section-title">Coût par modèle</div>
    <table>
      <thead><tr>
        <th>Modèle</th>
        <th class="sortable" onclick="setModelSort('turns')">Tours <span class="sort-icon" id="msort-turns"></span></th>
        <th class="sortable" onclick="setModelSort('input')">Entrée <span class="sort-icon" id="msort-input"></span></th>
        <th class="sortable" onclick="setModelSort('output')">Sortie <span class="sort-icon" id="msort-output"></span></th>
        <th class="sortable" onclick="setModelSort('cache_read')">Lecture cache <span class="sort-icon" id="msort-cache_read"></span></th>
        <th class="sortable" onclick="setModelSort('cache_creation')">Création cache <span class="sort-icon" id="msort-cache_creation"></span></th>
        <th class="sortable" onclick="setModelSort('cost')">Coût est. <span class="sort-icon" id="msort-cost"></span></th>
      </tr></thead>
      <tbody id="model-cost-body"></tbody>
    </table>
  </div>
  <div class="table-card" id="section-sessions">
    <div class="section-header"><div class="section-title">Sessions récentes</div><button class="export-btn" onclick="exportSessionsCSV()" title="Exporter toutes les sessions filtrées en CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Session</th>
        <th>Projet</th>
        <th class="sortable" onclick="setSessionSort('last')">Dernière activité <span class="sort-icon" id="sort-icon-last"></span></th>
        <th class="sortable" onclick="setSessionSort('duration_min')">Durée <span class="sort-icon" id="sort-icon-duration_min"></span></th>
        <th>Modèle</th>
        <th class="sortable" onclick="setSessionSort('turns')">Tours <span class="sort-icon" id="sort-icon-turns"></span></th>
        <th class="sortable" onclick="setSessionSort('input')">Entrée <span class="sort-icon" id="sort-icon-input"></span></th>
        <th class="sortable" onclick="setSessionSort('output')">Sortie <span class="sort-icon" id="sort-icon-output"></span></th>
        <th class="sortable" onclick="setSessionSort('cost')">Coût est. <span class="sort-icon" id="sort-icon-cost"></span></th>
      </tr></thead>
      <tbody id="sessions-body"></tbody>
    </table>
  </div>
  <div class="table-card" id="section-cost-projects">
    <div class="section-header"><div class="section-title">Coût par projet</div><button class="export-btn" onclick="exportProjectsCSV()" title="Exporter tous les projets en CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Projet</th>
        <th class="sortable" onclick="setProjectSort('sessions')">Sessions <span class="sort-icon" id="psort-sessions"></span></th>
        <th class="sortable" onclick="setProjectSort('turns')">Tours <span class="sort-icon" id="psort-turns"></span></th>
        <th class="sortable" onclick="setProjectSort('input')">Entrée <span class="sort-icon" id="psort-input"></span></th>
        <th class="sortable" onclick="setProjectSort('output')">Sortie <span class="sort-icon" id="psort-output"></span></th>
        <th class="sortable" onclick="setProjectSort('cost')">Coût est. <span class="sort-icon" id="psort-cost"></span></th>
      </tr></thead>
      <tbody id="project-cost-body"></tbody>
    </table>
  </div>
  <div class="table-card" id="section-cost-branches">
    <div class="section-header"><div class="section-title">Coût par projet et branche</div><button class="export-btn" onclick="exportProjectBranchCSV()" title="Exporter la répartition projet+branche en CSV">&#x2913; CSV</button></div>
    <table>
      <thead><tr>
        <th>Projet</th>
        <th>Branche</th>
        <th class="sortable" onclick="setProjectBranchSort('sessions')">Sessions <span class="sort-icon" id="pbsort-sessions"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('turns')">Tours <span class="sort-icon" id="pbsort-turns"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('input')">Entrée <span class="sort-icon" id="pbsort-input"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('output')">Sortie <span class="sort-icon" id="pbsort-output"></span></th>
        <th class="sortable" onclick="setProjectBranchSort('cost')">Coût est. <span class="sort-icon" id="pbsort-cost"></span></th>
      </tr></thead>
      <tbody id="project-branch-cost-body"></tbody>
    </table>
  </div>
</div>

<footer>
  <div class="footer-content">
    <p>Estimations de coût basées sur la tarification API Anthropic (<a href="https://claude.com/pricing#api" target="_blank">claude.com/pricing#api</a>), à jour avril 2026. Seuls les modèles dont le nom contient <em>opus</em>, <em>sonnet</em> ou <em>haiku</em> sont inclus dans le calcul des coûts. Les coûts réels pour les abonnés Max/Pro diffèrent de la tarification API.</p>
    <p>
      GitHub : <a href="https://github.com/phuryn/claude-usage" target="_blank">https://github.com/phuryn/claude-usage</a>
      &nbsp;&middot;&nbsp;
      Créé par : <a href="https://www.productcompass.pm" target="_blank">The Product Compass Newsletter</a>
      &nbsp;&middot;&nbsp;
      Licence : MIT
    </p>
  </div>
</footer>
  </main>
</div>

<script>
// ── Helpers ────────────────────────────────────────────────────────────────
function esc(s) {
  return String(s)
    .replace(/&/g, '&amp;')
    .replace(/</g, '&lt;')
    .replace(/>/g, '&gt;')
    .replace(/"/g, '&quot;')
    .replace(/'/g, '&#39;');
}

// ── State ──────────────────────────────────────────────────────────────────
let rawData = null;
let selectedModels = new Set();
let selectedRange = '30d';
let selectedProject = '';   // '' = tous projets
let charts = {};
let sessionSortCol = 'last';
let modelSortCol = 'cost';
let modelSortDir = 'desc';
let projectSortCol = 'cost';
let projectSortDir = 'desc';
let branchSortCol = 'cost';
let branchSortDir = 'desc';
let lastFilteredSessions = [];
let lastByProject = [];
let lastByProjectBranch = [];
let sessionSortDir = 'desc';
let hourlyTZ = 'local';  // 'local' or 'utc'

// ── Peak-hour config ───────────────────────────────────────────────────────
// Anthropic throttles Mon–Fri 05:00–11:00 PT. We approximate as fixed UTC hours
// 12–17 (matches PDT; during PST the window shifts by 1h — accepted simplification).
const PEAK_HOURS_UTC = new Set([12, 13, 14, 15, 16, 17]);

// Local-timezone offset in hours (signed). Fractional offsets (e.g. India UTC+5:30)
// are rounded to the nearest hour for bucket alignment.
function localOffsetHours() {
  return Math.round(-new Date().getTimezoneOffset() / 60);
}

// Return the UTC hour (0–23) corresponding to a displayed-hour bucket.
function displayHourToUTC(displayHour, tzMode) {
  if (tzMode === 'utc') return displayHour;
  return ((displayHour - localOffsetHours()) % 24 + 24) % 24;
}

// Return the displayed-hour bucket for a UTC hour.
function utcHourToDisplay(utcHour, tzMode) {
  if (tzMode === 'utc') return utcHour;
  return ((utcHour + localOffsetHours()) % 24 + 24) % 24;
}

function isPeakHour(displayHour, tzMode) {
  return PEAK_HOURS_UTC.has(displayHourToUTC(displayHour, tzMode));
}

function formatHourLabel(h) {
  return String(h).padStart(2, '0') + ':00';
}

function tzDisplayName(tzMode) {
  if (tzMode === 'utc') return 'UTC';
  try {
    return Intl.DateTimeFormat().resolvedOptions().timeZone || 'Local';
  } catch(e) {
    return 'Local';
  }
}

// ── Pricing (Anthropic API, April 2026) ────────────────────────────────────
const PRICING = {
  'claude-opus-4-7':   { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-opus-4-6':   { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-opus-4-5':   { input:  5.00, output: 25.00, cache_write:  6.25, cache_read: 0.50 },
  'claude-sonnet-4-7': { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-sonnet-4-6': { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-sonnet-4-5': { input:  3.00, output: 15.00, cache_write:  3.75, cache_read: 0.30 },
  'claude-haiku-4-7':  { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
  'claude-haiku-4-6':  { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
  'claude-haiku-4-5':  { input:  1.00, output:  5.00, cache_write:  1.25, cache_read: 0.10 },
};

function isBillable(model) {
  if (!model) return false;
  const m = model.toLowerCase();
  return m.includes('opus') || m.includes('sonnet') || m.includes('haiku');
}

function getPricing(model) {
  if (!model) return null;
  if (PRICING[model]) return PRICING[model];
  for (const key of Object.keys(PRICING)) {
    if (model.startsWith(key)) return PRICING[key];
  }
  const m = model.toLowerCase();
  if (m.includes('opus'))   return PRICING['claude-opus-4-7'];
  if (m.includes('sonnet')) return PRICING['claude-sonnet-4-6'];
  if (m.includes('haiku'))  return PRICING['claude-haiku-4-5'];
  return null;
}

function calcCost(model, inp, out, cacheRead, cacheCreation) {
  if (!isBillable(model)) return 0;
  const p = getPricing(model);
  if (!p) return 0;
  return (
    inp           * p.input       / 1e6 +
    out           * p.output      / 1e6 +
    cacheRead     * p.cache_read  / 1e6 +
    cacheCreation * p.cache_write / 1e6
  );
}

// ── Formatting ─────────────────────────────────────────────────────────────
function fmt(n) {
  if (n >= 1e9) return (n/1e9).toFixed(2)+'B';
  if (n >= 1e6) return (n/1e6).toFixed(2)+'M';
  if (n >= 1e3) return (n/1e3).toFixed(1)+'K';
  return n.toLocaleString();
}
function fmtCost(c)    { return '$' + c.toFixed(4); }
function fmtCostBig(c) { return '$' + c.toFixed(2); }

// ── Chart colors ─ palette FEEL'S dark ────────────────────────────────────
const TOKEN_COLORS = {
  input:          'rgba(74,158,255,0.85)',   // brand
  output:         'rgba(167,139,250,0.8)',   // violet (différencié de input)
  cache_read:     'rgba(52,211,153,0.65)',   // pos
  cache_creation: 'rgba(251,191,36,0.65)',   // warn
};
const MODEL_COLORS = ['#4a9eff','#a78bfa','#34d399','#fbbf24','#f472b6','#60a5fa','#22d3ee','#f87171'];
const AXIS_TICK   = '#94a3b8';   // muted
const AXIS_GRID   = '#1f3552';   // rule dark
const CARD_BG     = '#122238';   // surface dark (pour bordures de donut)

// ── Time range ─────────────────────────────────────────────────────────────
const RANGE_LABELS = { 'today': "Aujourd'hui", 'week': 'Cette semaine', 'month': 'Ce mois', 'prev-month': 'Mois précédent', '7d': '7 derniers jours', '30d': '30 derniers jours', '90d': '90 derniers jours', 'all': 'Tout l’historique' };
const RANGE_TICKS  = { 'today': 1, 'week': 7, 'month': 15, 'prev-month': 15, '7d': 7, '30d': 15, '90d': 13, 'all': 12 };
const VALID_RANGES = Object.keys(RANGE_LABELS);

function rangeIncludesToday(range) {
  if (range === 'all') return true;
  const { start, end } = getRangeBounds(range);
  const today = new Date().toISOString().slice(0, 10);
  if (start && today < start) return false;
  if (end && today > end) return false;
  return true;
}

function getRangeBounds(range) {
  if (range === 'all') return { start: null, end: null };
  const today = new Date();
  const iso = d => d.toISOString().slice(0, 10);
  if (range === 'today') {
    const t = iso(today);
    return { start: t, end: t };
  }
  if (range === 'week') {
    const day = today.getDay();
    const diffToMon = day === 0 ? 6 : day - 1;
    const mon = new Date(today); mon.setDate(today.getDate() - diffToMon);
    const sun = new Date(mon); sun.setDate(mon.getDate() + 6);
    return { start: iso(mon), end: iso(sun) };
  }
  if (range === 'month') {
    const start = new Date(today.getFullYear(), today.getMonth(), 1);
    const end = new Date(today.getFullYear(), today.getMonth() + 1, 0);
    return { start: iso(start), end: iso(end) };
  }
  if (range === 'prev-month') {
    const start = new Date(today.getFullYear(), today.getMonth() - 1, 1);
    const end = new Date(today.getFullYear(), today.getMonth(), 0);
    return { start: iso(start), end: iso(end) };
  }
  const days = range === '7d' ? 7 : range === '30d' ? 30 : 90;
  const d = new Date();
  d.setDate(d.getDate() - days);
  return { start: iso(d), end: null };
}

function readURLRange() {
  const p = new URLSearchParams(window.location.search).get('range');
  return VALID_RANGES.includes(p) ? p : '30d';
}

function setRange(range) {
  selectedRange = range;
  document.querySelectorAll('.pill[data-range]').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.range === range)
  );
  updateURL();
  applyFilter();
  scheduleAutoRefresh();
}

// ── Project filter (sidebar) ───────────────────────────────────────────────
function fmtCompactNum(n) {
  if (n >= 1e9) return (n / 1e9).toFixed(1).replace(/\.0$/, '') + 'B';
  if (n >= 1e6) return (n / 1e6).toFixed(1).replace(/\.0$/, '') + 'M';
  if (n >= 1e3) return (n / 1e3).toFixed(1).replace(/\.0$/, '') + 'k';
  return String(n);
}

function buildProjectFilter(allProjects) {
  const list = document.getElementById('project-list');
  const totalSessions = allProjects.reduce((a, p) => a + (p.sessions || 0), 0);
  // Refresh "Tous" row count
  const allEl = list.querySelector('[data-project=""]');
  if (allEl) allEl.querySelector('.project-count').textContent = totalSessions;
  // Rebuild project rows (preserve "Tous" first)
  list.querySelectorAll('.project-link[data-project]:not([data-project=""])').forEach(n => n.remove());
  for (const p of allProjects) {
    const a = document.createElement('a');
    a.className = 'nav-link project-link' + (p.project === selectedProject ? ' active' : '');
    a.dataset.project = p.project;
    a.onclick = () => setProjectFilter(a, p.project);
    a.innerHTML = `<span class="project-name" title="${esc(p.project)}">${esc(p.project)}</span>
                   <span class="project-count" title="${p.sessions} session(s) · ${fmtCompactNum(p.vol)} tokens">${p.sessions}</span>`;
    list.appendChild(a);
  }
  // Restore "Tous" active state if no specific project selected
  if (!selectedProject && allEl) allEl.classList.add('active');
}

function setProjectFilter(el, project) {
  selectedProject = project || '';
  document.querySelectorAll('#project-list .nav-link').forEach(a => a.classList.remove('active'));
  el.classList.add('active');
  updateURL();
  applyFilter();
}

function filterProjectList(query) {
  const q = (query || '').trim().toLowerCase();
  document.querySelectorAll('#project-list .project-link[data-project]:not([data-project=""])').forEach(a => {
    const name = (a.dataset.project || '').toLowerCase();
    a.classList.toggle('hidden', q && !name.includes(q));
  });
}

function setHourlyTZ(mode) {
  hourlyTZ = mode;
  document.querySelectorAll('.tz-btn').forEach(btn =>
    btn.classList.toggle('active', btn.dataset.tz === mode)
  );
  applyFilter();
}

// ── Model filter ───────────────────────────────────────────────────────────
function modelPriority(m) {
  const ml = m.toLowerCase();
  if (ml.includes('opus'))   return 0;
  if (ml.includes('sonnet')) return 1;
  if (ml.includes('haiku'))  return 2;
  return 3;
}

function readURLModels(allModels) {
  const param = new URLSearchParams(window.location.search).get('models');
  if (!param) return new Set(allModels.filter(m => isBillable(m)));
  const fromURL = new Set(param.split(',').map(s => s.trim()).filter(Boolean));
  return new Set(allModels.filter(m => fromURL.has(m)));
}

function isDefaultModelSelection(allModels) {
  const billable = allModels.filter(m => isBillable(m));
  if (selectedModels.size !== billable.length) return false;
  return billable.every(m => selectedModels.has(m));
}

function buildFilterUI(allModels) {
  const sorted = [...allModels].sort((a, b) => {
    const pa = modelPriority(a), pb = modelPriority(b);
    return pa !== pb ? pa - pb : a.localeCompare(b);
  });
  selectedModels = readURLModels(allModels);
  const container = document.getElementById('model-checkboxes');
  container.innerHTML = sorted.map(m => {
    const checked = selectedModels.has(m);
    return `<label class="model-cb-label ${checked ? 'checked' : ''}" data-model="${esc(m)}">
      <input type="checkbox" value="${esc(m)}" ${checked ? 'checked' : ''} onchange="onModelToggle(this)">
      ${esc(m)}
    </label>`;
  }).join('');
}

function onModelToggle(cb) {
  const label = cb.closest('label');
  if (cb.checked) { selectedModels.add(cb.value);    label.classList.add('checked'); }
  else            { selectedModels.delete(cb.value); label.classList.remove('checked'); }
  updateURL();
  applyFilter();
}

function selectAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = true; selectedModels.add(cb.value); cb.closest('label').classList.add('checked');
  });
  updateURL(); applyFilter();
}

function clearAllModels() {
  document.querySelectorAll('#model-checkboxes input').forEach(cb => {
    cb.checked = false; selectedModels.delete(cb.value); cb.closest('label').classList.remove('checked');
  });
  updateURL(); applyFilter();
}

// ── URL persistence ────────────────────────────────────────────────────────
function updateURL() {
  const allModels = Array.from(document.querySelectorAll('#model-checkboxes input')).map(cb => cb.value);
  const params = new URLSearchParams();
  if (selectedRange !== '30d') params.set('range', selectedRange);
  if (!isDefaultModelSelection(allModels)) params.set('models', Array.from(selectedModels).join(','));
  if (selectedProject) params.set('project', selectedProject);
  const search = params.toString() ? '?' + params.toString() : '';
  history.replaceState(null, '', window.location.pathname + search);
}

function readURLProject() {
  return new URLSearchParams(window.location.search).get('project') || '';
}

// ── Session sort ───────────────────────────────────────────────────────────
function setSessionSort(col) {
  if (sessionSortCol === col) {
    sessionSortDir = sessionSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    sessionSortCol = col;
    sessionSortDir = 'desc';
  }
  updateSortIcons();
  applyFilter();
}

function updateSortIcons() {
  document.querySelectorAll('.sort-icon').forEach(el => el.textContent = '');
  const icon = document.getElementById('sort-icon-' + sessionSortCol);
  if (icon) icon.textContent = sessionSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortSessions(sessions) {
  return [...sessions].sort((a, b) => {
    let av, bv;
    if (sessionSortCol === 'cost') {
      av = calcCost(a.model, a.input, a.output, a.cache_read, a.cache_creation);
      bv = calcCost(b.model, b.input, b.output, b.cache_read, b.cache_creation);
    } else if (sessionSortCol === 'duration_min') {
      av = parseFloat(a.duration_min) || 0;
      bv = parseFloat(b.duration_min) || 0;
    } else {
      av = a[sessionSortCol] ?? 0;
      bv = b[sessionSortCol] ?? 0;
    }
    if (av < bv) return sessionSortDir === 'desc' ? 1 : -1;
    if (av > bv) return sessionSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

// ── Aggregation & filtering ────────────────────────────────────────────────
function applyFilter() {
  if (!rawData) return;

  const { start, end } = getRangeBounds(selectedRange);

  // Filter daily rows by model + date range + project
  const filteredDaily = rawData.daily_by_model.filter(r =>
    selectedModels.has(r.model)
    && (!start || r.day >= start)
    && (!end || r.day <= end)
    && (!selectedProject || r.project === selectedProject)
  );

  // Daily chart: aggregate by day
  const dailyMap = {};
  for (const r of filteredDaily) {
    if (!dailyMap[r.day]) dailyMap[r.day] = { day: r.day, input: 0, output: 0, cache_read: 0, cache_creation: 0 };
    const d = dailyMap[r.day];
    d.input          += r.input;
    d.output         += r.output;
    d.cache_read     += r.cache_read;
    d.cache_creation += r.cache_creation;
  }
  const daily = Object.values(dailyMap).sort((a, b) => a.day.localeCompare(b.day));

  // By model: aggregate tokens + turns from daily data
  const modelMap = {};
  for (const r of filteredDaily) {
    if (!modelMap[r.model]) modelMap[r.model] = { model: r.model, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0 };
    const m = modelMap[r.model];
    m.input          += r.input;
    m.output         += r.output;
    m.cache_read     += r.cache_read;
    m.cache_creation += r.cache_creation;
    m.turns          += r.turns;
  }

  // Filter sessions by model + date range + project
  const filteredSessions = rawData.sessions_all.filter(s =>
    selectedModels.has(s.model)
    && (!start || s.last_date >= start)
    && (!end || s.last_date <= end)
    && (!selectedProject || s.project === selectedProject)
  );

  // Add session counts into modelMap
  for (const s of filteredSessions) {
    if (modelMap[s.model]) modelMap[s.model].sessions++;
  }

  const byModel = Object.values(modelMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // By project: aggregate from filtered sessions
  const projMap = {};
  for (const s of filteredSessions) {
    if (!projMap[s.project]) projMap[s.project] = { project: s.project, input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0 };
    const p = projMap[s.project];
    p.input          += s.input;
    p.output         += s.output;
    p.cache_read     += s.cache_read;
    p.cache_creation += s.cache_creation;
    p.turns          += s.turns;
    p.sessions++;
    p.cost += calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
  }
  const byProject = Object.values(projMap).sort((a, b) => (b.input + b.output) - (a.input + a.output));

  // By project+branch: aggregate from filtered sessions
  const projBranchMap = {};
  for (const s of filteredSessions) {
    const key = s.project + '\x00' + (s.branch || '');
    if (!projBranchMap[key]) projBranchMap[key] = { project: s.project, branch: s.branch || '', input: 0, output: 0, cache_read: 0, cache_creation: 0, turns: 0, sessions: 0, cost: 0 };
    const pb = projBranchMap[key];
    pb.input          += s.input;
    pb.output         += s.output;
    pb.cache_read     += s.cache_read;
    pb.cache_creation += s.cache_creation;
    pb.turns          += s.turns;
    pb.sessions++;
    pb.cost += calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
  }
  const byProjectBranch = Object.values(projBranchMap).sort((a, b) => b.cost - a.cost);

  // Totals
  const totals = {
    sessions:       filteredSessions.length,
    turns:          byModel.reduce((s, m) => s + m.turns, 0),
    input:          byModel.reduce((s, m) => s + m.input, 0),
    output:         byModel.reduce((s, m) => s + m.output, 0),
    cache_read:     byModel.reduce((s, m) => s + m.cache_read, 0),
    cache_creation: byModel.reduce((s, m) => s + m.cache_creation, 0),
    cost:           byModel.reduce((s, m) => s + calcCost(m.model, m.input, m.output, m.cache_read, m.cache_creation), 0),
  };

  // Hourly aggregation (filtered by model + range + project, then bucketed by UTC hour)
  const hourlySrc = (rawData.hourly_by_model || []).filter(r =>
    selectedModels.has(r.model)
    && (!start || r.day >= start)
    && (!end || r.day <= end)
    && (!selectedProject || r.project === selectedProject)
  );
  const hourlyAgg = aggregateHourly(hourlySrc, hourlyTZ);

  // Update daily chart title
  document.getElementById('daily-chart-title').textContent = 'Tokens par jour \u00b7 ' + RANGE_LABELS[selectedRange];
  document.getElementById('hourly-chart-title').textContent = 'Distribution horaire moyenne \u00b7 ' + RANGE_LABELS[selectedRange];

  renderStats(totals);
  renderDailyChart(daily);
  renderHourlyChart(hourlyAgg);
  renderModelChart(byModel);
  renderProjectChart(byProject);
  lastFilteredSessions = sortSessions(filteredSessions);
  lastByProject = sortProjects(byProject);
  lastByProjectBranch = sortProjectBranch(byProjectBranch);
  renderSessionsTable(lastFilteredSessions.slice(0, 20));
  renderModelCostTable(byModel);
  renderProjectCostTable(lastByProject.slice(0, 20));
  renderProjectBranchCostTable(lastByProjectBranch.slice(0, 20));
}

// ── Renderers ──────────────────────────────────────────────────────────────
function renderStats(t) {
  const rangeLabel = RANGE_LABELS[selectedRange].toLowerCase();
  const stats = [
    { label: 'Sessions',         value: t.sessions.toLocaleString(), sub: rangeLabel },
    { label: 'Tours',            value: fmt(t.turns),                sub: rangeLabel },
    { label: 'Tokens d’entrée',  value: fmt(t.input),                sub: rangeLabel },
    { label: 'Tokens de sortie', value: fmt(t.output),               sub: rangeLabel },
    { label: 'Lecture cache',    value: fmt(t.cache_read),           sub: 'depuis le cache prompt' },
    { label: 'Création cache',   value: fmt(t.cache_creation),       sub: 'écritures vers le cache prompt' },
    { label: 'Coût estimé',      value: fmtCostBig(t.cost),          sub: 'Tarification API, avr. 2026', color: '#34d399' },
  ];
  document.getElementById('stats-row').innerHTML = stats.map(s => `
    <div class="stat-card">
      <div class="label">${s.label}</div>
      <div class="value" style="${s.color ? 'color:' + s.color : ''}">${esc(s.value)}</div>
      ${s.sub ? `<div class="sub">${esc(s.sub)}</div>` : ''}
    </div>
  `).join('');
}

// Bucket rows into 24 hours (display-TZ), summing turns + output, and count
// the unique days in the input so the caller can compute per-day averages.
function aggregateHourly(rows, tzMode) {
  const byHour = {};
  for (let h = 0; h < 24; h++) byHour[h] = { turns: 0, output: 0 };
  const days = new Set();
  for (const r of rows) {
    const displayHour = utcHourToDisplay(r.hour, tzMode);
    byHour[displayHour].turns  += r.turns  || 0;
    byHour[displayHour].output += r.output || 0;
    if (r.day) days.add(r.day);
  }
  const dayCount = days.size;
  const hours = [];
  for (let h = 0; h < 24; h++) {
    hours.push({
      hour:       h,
      avgTurns:   dayCount ? byHour[h].turns  / dayCount : 0,
      avgOutput:  dayCount ? byHour[h].output / dayCount : 0,
      totalTurns: byHour[h].turns,
      peak:       isPeakHour(h, tzMode),
    });
  }
  return { hours, dayCount };
}

function renderHourlyChart(agg) {
  const dayCountEl = document.getElementById('hourly-day-count');
  dayCountEl.textContent = agg.dayCount
    ? agg.dayCount + ' jour' + (agg.dayCount === 1 ? '' : 's') + ' moyenné' + (agg.dayCount === 1 ? '' : 's') + ' · ' + tzDisplayName(hourlyTZ)
    : 'Aucune donnée · ' + tzDisplayName(hourlyTZ);

  const ctx = document.getElementById('chart-hourly').getContext('2d');
  if (charts.hourly) charts.hourly.destroy();

  const labels = agg.hours.map(h => (h.peak ? '⚡ ' : '') + formatHourLabel(h.hour));
  const turns  = agg.hours.map(h => h.avgTurns);
  const output = agg.hours.map(h => h.avgOutput);
  const barColors = agg.hours.map(h => h.peak ? 'rgba(248,113,113,0.8)' : TOKEN_COLORS.input);

  charts.hourly = new Chart(ctx, {
    data: {
      labels: labels,
      datasets: [
        {
          type: 'bar',
          label: 'Tours moyens / h',
          data: turns,
          backgroundColor: barColors,
          yAxisID: 'y',
          order: 2,
        },
        {
          type: 'line',
          label: 'Tokens sortie moyens / h',
          data: output,
          borderColor: TOKEN_COLORS.output,
          backgroundColor: 'rgba(167,139,250,0.15)',
          borderWidth: 2,
          pointRadius: 2,
          tension: 0.3,
          yAxisID: 'y1',
          order: 1,
        },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      interaction: { mode: 'index', intersect: false },
      plugins: {
        legend: { labels: { color: AXIS_TICK, boxWidth: 12 } },
        tooltip: {
          callbacks: {
            title: (items) => {
              if (!items.length) return '';
              const idx = items[0].dataIndex;
              const h = agg.hours[idx];
              const base = formatHourLabel(h.hour) + ' ' + tzDisplayName(hourlyTZ);
              return h.peak ? base + ' · Pointe, heures US Anthropic' : base;
            },
            label: (item) => {
              if (item.dataset.label && item.dataset.label.indexOf('Tours') !== -1) {
                return ' Tours moy. : ' + item.parsed.y.toFixed(2);
              }
              return ' Sortie moy. : ' + fmt(item.parsed.y);
            },
          }
        },
      },
      scales: {
        x: { ticks: { color: AXIS_TICK, maxRotation: 0, autoSkip: false, font: { size: 10 } }, grid: { color: AXIS_GRID } },
        y:  { position: 'left',  beginAtZero: true, ticks: { color: AXIS_TICK, callback: v => v.toFixed(1) },     grid: { color: AXIS_GRID }, title: { display: true, text: 'Tours moyens / h',         color: AXIS_TICK, font: { size: 11 } } },
        y1: { position: 'right', beginAtZero: true, ticks: { color: AXIS_TICK, callback: v => fmt(v) }, grid: { drawOnChartArea: false },   title: { display: true, text: 'Tokens sortie moyens / h', color: AXIS_TICK, font: { size: 11 } } },
      }
    }
  });
}

function renderDailyChart(daily) {
  const ctx = document.getElementById('chart-daily').getContext('2d');
  if (charts.daily) charts.daily.destroy();
  charts.daily = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: daily.map(d => d.day),
      datasets: [
        { label: 'Entrée',         data: daily.map(d => d.input),          backgroundColor: TOKEN_COLORS.input,          stack: 'io',    yAxisID: 'y1' },
        { label: 'Sortie',         data: daily.map(d => d.output),         backgroundColor: TOKEN_COLORS.output,         stack: 'io',    yAxisID: 'y1' },
        { label: 'Lecture cache',  data: daily.map(d => d.cache_read),     backgroundColor: TOKEN_COLORS.cache_read,     stack: 'cache', yAxisID: 'y' },
        { label: 'Création cache', data: daily.map(d => d.cache_creation), backgroundColor: TOKEN_COLORS.cache_creation, stack: 'cache', yAxisID: 'y' },
      ]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: { legend: { labels: { color: AXIS_TICK, boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: AXIS_TICK, maxTicksLimit: RANGE_TICKS[selectedRange] }, grid: { color: AXIS_GRID } },
        y:  { position: 'left',  ticks: { color: '#34d399', callback: v => fmt(v) }, grid: { color: AXIS_GRID }, title: { display: true, text: 'Cache', color: '#34d399' } },
        y1: { position: 'right', ticks: { color: '#4a9eff', callback: v => fmt(v) }, grid: { drawOnChartArea: false },    title: { display: true, text: 'Input / Output', color: '#4a9eff' } },
      }
    }
  });
}

function renderModelChart(byModel) {
  const ctx = document.getElementById('chart-model').getContext('2d');
  if (charts.model) charts.model.destroy();
  if (!byModel.length) { charts.model = null; return; }
  charts.model = new Chart(ctx, {
    type: 'doughnut',
    data: {
      labels: byModel.map(m => m.model),
      datasets: [{ data: byModel.map(m => m.input + m.output), backgroundColor: MODEL_COLORS, borderWidth: 2, borderColor: CARD_BG }]
    },
    options: {
      responsive: true, maintainAspectRatio: false,
      plugins: {
        legend: { position: 'bottom', labels: { color: AXIS_TICK, boxWidth: 12, font: { size: 11 } } },
        tooltip: { callbacks: { label: ctx => ` ${ctx.label}: ${fmt(ctx.raw)} tokens` } }
      }
    }
  });
}

function renderProjectChart(byProject) {
  const top = byProject.slice(0, 10);
  const ctx = document.getElementById('chart-project').getContext('2d');
  if (charts.project) charts.project.destroy();
  if (!top.length) { charts.project = null; return; }
  charts.project = new Chart(ctx, {
    type: 'bar',
    data: {
      labels: top.map(p => p.project.length > 22 ? '\u2026' + p.project.slice(-20) : p.project),
      datasets: [
        { label: 'Entrée', data: top.map(p => p.input),  backgroundColor: TOKEN_COLORS.input },
        { label: 'Sortie', data: top.map(p => p.output), backgroundColor: TOKEN_COLORS.output },
      ]
    },
    options: {
      indexAxis: 'y', responsive: true, maintainAspectRatio: false,
      plugins: { legend: { labels: { color: AXIS_TICK, boxWidth: 12 } } },
      scales: {
        x: { ticks: { color: AXIS_TICK, callback: v => fmt(v) }, grid: { color: AXIS_GRID } },
        y: { ticks: { color: AXIS_TICK, font: { size: 11 } }, grid: { color: AXIS_GRID } },
      }
    }
  });
}

function renderSessionsTable(sessions) {
  document.getElementById('sessions-body').innerHTML = sessions.map(s => {
    const cost = calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    const costCell = isBillable(s.model)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    let nameLine;
    if (s.name && s.name_source === 'manual') {
      nameLine = `<div style="font-weight:600">${esc(s.name)}</div>`;
    } else if (s.name) {
      nameLine = `<div style="font-weight:500;color:#94a3b8" title="Sujet déduit auto (pas de // dans le 1er prompt)">${esc(s.name)} <span style="font-size:9px;opacity:0.6">auto</span></div>`;
    } else {
      nameLine = `<div class="muted" style="font-style:italic">sans nom</div>`;
    }
    const sessionCell = `<td>${nameLine}<div class="muted" style="font-family:monospace;font-size:10px">${esc(s.session_id)}&hellip;</div></td>`;
    return `<tr>
      ${sessionCell}
      <td>${esc(s.project)}</td>
      <td class="muted">${esc(s.last)}</td>
      <td class="muted">${esc(s.duration_min)}m</td>
      <td><span class="model-tag">${esc(s.model)}</span></td>
      <td class="num">${s.turns}</td>
      <td class="num">${fmt(s.input)}</td>
      <td class="num">${fmt(s.output)}</td>
      ${costCell}
    </tr>`;
  }).join('');
}

function setModelSort(col) {
  if (modelSortCol === col) {
    modelSortDir = modelSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    modelSortCol = col;
    modelSortDir = 'desc';
  }
  updateModelSortIcons();
  applyFilter();
}

function updateModelSortIcons() {
  document.querySelectorAll('[id^="msort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('msort-' + modelSortCol);
  if (icon) icon.textContent = modelSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortModels(byModel) {
  return [...byModel].sort((a, b) => {
    let av, bv;
    if (modelSortCol === 'cost') {
      av = calcCost(a.model, a.input, a.output, a.cache_read, a.cache_creation);
      bv = calcCost(b.model, b.input, b.output, b.cache_read, b.cache_creation);
    } else {
      av = a[modelSortCol] ?? 0;
      bv = b[modelSortCol] ?? 0;
    }
    if (av < bv) return modelSortDir === 'desc' ? 1 : -1;
    if (av > bv) return modelSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderModelCostTable(byModel) {
  document.getElementById('model-cost-body').innerHTML = sortModels(byModel).map(m => {
    const cost = calcCost(m.model, m.input, m.output, m.cache_read, m.cache_creation);
    const costCell = isBillable(m.model)
      ? `<td class="cost">${fmtCost(cost)}</td>`
      : `<td class="cost-na">n/a</td>`;
    return `<tr>
      <td><span class="model-tag">${esc(m.model)}</span></td>
      <td class="num">${fmt(m.turns)}</td>
      <td class="num">${fmt(m.input)}</td>
      <td class="num">${fmt(m.output)}</td>
      <td class="num">${fmt(m.cache_read)}</td>
      <td class="num">${fmt(m.cache_creation)}</td>
      ${costCell}
    </tr>`;
  }).join('');
}

// ── Project cost table sorting ────────────────────────────────────────────
function setProjectSort(col) {
  if (projectSortCol === col) {
    projectSortDir = projectSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    projectSortCol = col;
    projectSortDir = 'desc';
  }
  updateProjectSortIcons();
  applyFilter();
}

function updateProjectSortIcons() {
  document.querySelectorAll('[id^="psort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('psort-' + projectSortCol);
  if (icon) icon.textContent = projectSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjects(byProject) {
  return [...byProject].sort((a, b) => {
    const av = a[projectSortCol] ?? 0;
    const bv = b[projectSortCol] ?? 0;
    if (av < bv) return projectSortDir === 'desc' ? 1 : -1;
    if (av > bv) return projectSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderProjectCostTable(byProject) {
  document.getElementById('project-cost-body').innerHTML = sortProjects(byProject).map(p => {
    return `<tr>
      <td>${esc(p.project)}</td>
      <td class="num">${p.sessions}</td>
      <td class="num">${fmt(p.turns)}</td>
      <td class="num">${fmt(p.input)}</td>
      <td class="num">${fmt(p.output)}</td>
      <td class="cost">${fmtCost(p.cost)}</td>
    </tr>`;
  }).join('');
}

// ── Project+Branch cost table sorting ────────────────────────────────────
function setProjectBranchSort(col) {
  if (branchSortCol === col) {
    branchSortDir = branchSortDir === 'desc' ? 'asc' : 'desc';
  } else {
    branchSortCol = col;
    branchSortDir = 'desc';
  }
  updateProjectBranchSortIcons();
  applyFilter();
}

function updateProjectBranchSortIcons() {
  document.querySelectorAll('[id^="pbsort-"]').forEach(el => el.textContent = '');
  const icon = document.getElementById('pbsort-' + branchSortCol);
  if (icon) icon.textContent = branchSortDir === 'desc' ? ' \u25bc' : ' \u25b2';
}

function sortProjectBranch(rows) {
  return [...rows].sort((a, b) => {
    const pa = (a.project || '').toLowerCase();
    const pb = (b.project || '').toLowerCase();
    if (pa < pb) return -1;
    if (pa > pb) return 1;
    const av = a[branchSortCol] ?? 0;
    const bv = b[branchSortCol] ?? 0;
    if (av < bv) return branchSortDir === 'desc' ? 1 : -1;
    if (av > bv) return branchSortDir === 'desc' ? -1 : 1;
    return 0;
  });
}

function renderProjectBranchCostTable(rows) {
  document.getElementById('project-branch-cost-body').innerHTML = sortProjectBranch(rows).map(pb => {
    return `<tr>
      <td>${esc(pb.project)}</td>
      <td class="muted" style="font-family:monospace">${esc(pb.branch || '\u2014')}</td>
      <td class="num">${pb.sessions}</td>
      <td class="num">${fmt(pb.turns)}</td>
      <td class="num">${fmt(pb.input)}</td>
      <td class="num">${fmt(pb.output)}</td>
      <td class="cost">${fmtCost(pb.cost)}</td>
    </tr>`;
  }).join('');
}

// ── CSV Export ────────────────────────────────────────────────────────────
function csvField(val) {
  const s = String(val);
  if (s.includes(',') || s.includes('"') || s.includes('\n')) {
    return '"' + s.replace(/"/g, '""') + '"';
  }
  return s;
}

function csvTimestamp() {
  const d = new Date();
  return d.getFullYear() + '-' + String(d.getMonth()+1).padStart(2,'0') + '-' + String(d.getDate()).padStart(2,'0')
    + '_' + String(d.getHours()).padStart(2,'0') + String(d.getMinutes()).padStart(2,'0');
}

function downloadCSV(reportType, header, rows) {
  const lines = [header.map(csvField).join(',')];
  for (const row of rows) {
    lines.push(row.map(csvField).join(','));
  }
  const blob = new Blob([lines.join('\n')], { type: 'text/csv;charset=utf-8;' });
  const a = document.createElement('a');
  a.href = URL.createObjectURL(blob);
  a.download = reportType + '_' + csvTimestamp() + '.csv';
  a.click();
  URL.revokeObjectURL(a.href);
}

function exportSessionsCSV() {
  const header = ['Session', 'Projet', 'Dernière activité', 'Durée (min)', 'Modèle', 'Tours', 'Entrée', 'Sortie', 'Lecture cache', 'Création cache', 'Coût est.'];
  const rows = lastFilteredSessions.map(s => {
    const cost = calcCost(s.model, s.input, s.output, s.cache_read, s.cache_creation);
    return [s.session_id, s.project, s.last, s.duration_min, s.model, s.turns, s.input, s.output, s.cache_read, s.cache_creation, cost.toFixed(4)];
  });
  downloadCSV('sessions', header, rows);
}

function exportProjectsCSV() {
  const header = ['Projet', 'Sessions', 'Tours', 'Entrée', 'Sortie', 'Lecture cache', 'Création cache', 'Coût est.'];
  const rows = lastByProject.map(p => {
    return [p.project, p.sessions, p.turns, p.input, p.output, p.cache_read, p.cache_creation, p.cost.toFixed(4)];
  });
  downloadCSV('projects', header, rows);
}

function exportProjectBranchCSV() {
  const header = ['Projet', 'Branche', 'Sessions', 'Tours', 'Entrée', 'Sortie', 'Lecture cache', 'Création cache', 'Coût est.'];
  const rows = lastByProjectBranch.map(pb => {
    return [pb.project, pb.branch, pb.sessions, pb.turns, pb.input, pb.output, pb.cache_read, pb.cache_creation, pb.cost.toFixed(4)];
  });
  downloadCSV('projects_by_branch', header, rows);
}

// ── Rescan ────────────────────────────────────────────────────────────────
async function triggerRescan() {
  const btn = document.getElementById('rescan-btn');
  btn.disabled = true;
  btn.textContent = '\u21bb Analyse en cours\u2026';
  try {
    const resp = await fetch('/api/rescan', { method: 'POST' });
    const d = await resp.json();
    btn.textContent = '\u21bb Rescan (' + d.new + ' nouv., ' + d.updated + ' maj)';
    await loadData();
  } catch(e) {
    btn.textContent = '\u21bb Rescan (erreur)';
    console.error(e);
  }
  setTimeout(() => { btn.textContent = '\u21bb Rescanner'; btn.disabled = false; }, 3000);
}

// ── Data loading ───────────────────────────────────────────────────────────
async function loadData() {
  try {
    const resp = await fetch('/api/data');
    const d = await resp.json();
    if (d.error) {
      document.body.innerHTML = '<div style="padding:40px;color:#f87171">' + esc(d.error) + '</div>';
      return;
    }
    const refreshNote = rangeIncludesToday(selectedRange) ? ' \u00b7 Actualisation auto dans 30 s' : '';
    document.getElementById('meta').textContent = 'Mis \u00e0 jour : ' + d.generated_at + refreshNote;

    const isFirstLoad = rawData === null;
    rawData = d;

    if (isFirstLoad) {
      // Restore range from URL, mark active button
      selectedRange = readURLRange();
      selectedProject = readURLProject();
      document.querySelectorAll('.pill[data-range]').forEach(btn =>
        btn.classList.toggle('active', btn.dataset.range === selectedRange)
      );
      // Mark default TZ button active
      document.querySelectorAll('.tz-btn').forEach(btn =>
        btn.classList.toggle('active', btn.dataset.tz === hourlyTZ)
      );
      // Build model filter (reads URL for model selection too)
      buildFilterUI(d.all_models);
      updateSortIcons();
      updateModelSortIcons();
      updateProjectSortIcons();
      updateProjectBranchSortIcons();
    }
    // Always rebuild project list (counts may change after rescan)
    buildProjectFilter(d.all_projects || []);

    applyFilter();
  } catch(e) {
    console.error(e);
  }
}

let autoRefreshTimer = null;
function scheduleAutoRefresh() {
  if (autoRefreshTimer) { clearInterval(autoRefreshTimer); autoRefreshTimer = null; }
  if (rangeIncludesToday(selectedRange)) {
    autoRefreshTimer = setInterval(loadData, 30000);
  }
}

loadData();
scheduleAutoRefresh();
</script>
</body>
</html>
"""


# Refuse les en-têtes Host étrangers (protection contre le DNS rebinding).
# Pour un accès depuis le réseau (HOST=0.0.0.0), ajouter le nom voulu dans ALLOWED_HOSTS.
DEFAULT_ALLOWED_HOSTS = ("127.0.0.1", "localhost", "::1")


def _allowed_hosts():
    extra = os.environ.get("ALLOWED_HOSTS", "")
    return set(DEFAULT_ALLOWED_HOSTS) | {h.strip().lower() for h in extra.split(",") if h.strip()}


def _host_name(header):
    h = (header or "").strip().lower()
    if h.startswith("["):
        return h[1:h.find("]")] if "]" in h else ""
    return h.rsplit(":", 1)[0] if ":" in h else h


class DashboardHandler(BaseHTTPRequestHandler):
    def log_message(self, format, *args):
        pass

    def _reject_foreign_host(self):
        if _host_name(self.headers.get("Host")) in _allowed_hosts():
            return False
        self.send_response(403)
        self.end_headers()
        return True

    def do_GET(self):
        if self._reject_foreign_host():
            return
        if self.path in ("/", "/index.html"):
            self.send_response(200)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.end_headers()
            self.wfile.write(HTML_TEMPLATE.encode("utf-8"))

        elif self.path == "/api/data":
            data = get_dashboard_data()
            body = json.dumps(data).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        elif self.path.startswith("/assets/"):
            # Static assets servis depuis ./assets/ (relatif au dashboard.py).
            asset_root = (Path(__file__).resolve().parent / "assets").resolve()
            rel = self.path[len("/assets/"):].split("?", 1)[0]
            target = (asset_root / rel).resolve()
            # Anti-traversée : doit rester sous asset_root et exister.
            if not str(target).startswith(str(asset_root) + os.sep) or not target.is_file():
                self.send_response(404)
                self.end_headers()
                return
            ext = target.suffix.lower()
            mime = {
                ".png": "image/png",
                ".jpg": "image/jpeg",
                ".jpeg": "image/jpeg",
                ".svg": "image/svg+xml",
                ".webp": "image/webp",
                ".ico": "image/x-icon",
            }.get(ext, "application/octet-stream")
            body = target.read_bytes()
            self.send_response(200)
            self.send_header("Content-Type", mime)
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "public, max-age=3600")
            self.end_headers()
            self.wfile.write(body)

        else:
            self.send_response(404)
            self.end_headers()

    def do_POST(self):
        if self._reject_foreign_host():
            return
        if self.path == "/api/rescan":
            # Full rebuild: delete DB and rescan from scratch.
            # Pass DB_PATH / DEFAULT_PROJECTS_DIRS explicitly so tests that
            # patch the module globals are honored (scan's defaults are
            # frozen at def time and would otherwise target the real paths).
            import scanner
            db_path = DB_PATH
            if db_path.exists():
                db_path.unlink()
            result = scanner.scan(
                db_path=db_path,
                projects_dirs=scanner.DEFAULT_PROJECTS_DIRS,
                verbose=False,
            )
            body = json.dumps(result).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)
        else:
            self.send_response(404)
            self.end_headers()


def serve(host=None, port=None):
    host = host or os.environ.get("HOST", "localhost")
    port = port or int(os.environ.get("PORT", "8080"))
    server = HTTPServer((host, port), DashboardHandler)
    print(f"Dashboard running at http://{host}:{port}")
    print("Press Ctrl+C to stop.")
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nStopped.")


if __name__ == "__main__":
    serve()
