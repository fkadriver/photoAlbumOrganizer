"""
Web-based viewer for photo organizer processing reports.

Uses Python stdlib http.server — no Flask or other dependencies required.
Proxies Immich thumbnails to avoid CORS issues and hide the API key.
"""

import json
import os
import sys
import logging
from datetime import datetime, timezone
from http.server import HTTPServer, BaseHTTPRequestHandler
from urllib.parse import urlparse, parse_qs
from pathlib import Path

# Will be set by start_viewer()
_report_path = None
_report_dir = None
_output_dir = None  # base output directory for writing HDR/face-swap files
_immich_client = None
_apple_source = None   # ApplePhotoSource instance, set when source_type == 'apple'
_local_file_cache = {}  # {asset_id: filepath}


def _build_local_file_cache():
    """Build a mapping of asset_id -> local filepath from the report."""
    global _local_file_cache
    _local_file_cache = {}
    try:
        with open(_report_path) as f:
            report = json.load(f)
        for group in report.get('groups', []):
            for photo in group.get('photos', []):
                asset_id = photo.get('asset_id')
                filepath = photo.get('filepath') or photo.get('local_path')
                if asset_id and filepath:
                    _local_file_cache[asset_id] = filepath
    except Exception:
        pass


def _get_local_filepath(asset_id: str):
    """Get local filepath for an asset_id if available."""
    if not _local_file_cache:
        _build_local_file_cache()
    return _local_file_cache.get(asset_id)


def _generate_thumbnail(filepath: str, max_size: int = 250):
    """Generate a thumbnail from a local image file."""
    try:
        from PIL import Image
        import io

        img = Image.open(filepath)
        img.thumbnail((max_size, max_size), Image.Resampling.LANCZOS)

        # Handle RGBA images (convert to RGB for JPEG)
        if img.mode in ('RGBA', 'P'):
            img = img.convert('RGB')

        buffer = io.BytesIO()
        img.save(buffer, format='JPEG', quality=85)
        return buffer.getvalue()
    except ImportError:
        # PIL not available - return full file
        return Path(filepath).read_bytes() if Path(filepath).exists() else None
    except Exception:
        return None


def _load_report():
    """Load the processing report from disk."""
    try:
        with open(_report_path) as f:
            return json.load(f)
    except Exception as e:
        return {"error": str(e), "groups": [], "metadata": {}}


def _save_report(report):
    """Save updated report back to disk."""
    try:
        with open(_report_path, "w") as f:
            json.dump(report, f, indent=2, default=str)
    except Exception as e:
        logging.warning(f"Failed to update report: {e}")


# ---------- Embedded HTML/JS frontend ----------

_FRONTEND_HTML = r"""<!DOCTYPE html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Photo Organizer Viewer</title>
<style>
  :root { --accent: #4a90d9; --bg: #1a1a2e; --card: #16213e; --text: #e0e0e0; --best: #27ae60;
          --danger: #e74c3c; --warn: #e67e22; }
  * { box-sizing: border-box; margin: 0; padding: 0; }
  body { font-family: -apple-system, BlinkMacSystemFont, 'Segoe UI', Roboto, sans-serif;
         background: var(--bg); color: var(--text); }
  header { background: var(--card); padding: 1rem 2rem; display: flex; align-items: center;
           justify-content: space-between; border-bottom: 2px solid var(--accent); }
  header h1 { font-size: 1.3rem; }
  .stats { font-size: 0.85rem; opacity: 0.7; }
  .controls { padding: 0.8rem 2rem; display: flex; gap: 1rem; align-items: center;
              background: var(--card); border-bottom: 1px solid #333; flex-wrap: wrap; }
  .controls input[type=text] { padding: 0.4rem 0.8rem; border-radius: 4px; border: 1px solid #555;
                                background: #222; color: var(--text); width: 260px; }
  .controls label { font-size: 0.85rem; cursor: pointer; }
  .grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(320px, 1fr));
          gap: 1rem; padding: 1.5rem 2rem; }
  .group-card { background: var(--card); border-radius: 8px; overflow: hidden;
                cursor: pointer; transition: transform 0.15s; border: 2px solid transparent; }
  .group-card:hover { transform: translateY(-2px); border-color: var(--accent); }
  .group-card.selected { border-color: var(--warn); }
  .group-header { padding: 0.6rem 0.8rem; font-size: 0.85rem; display: flex;
                  justify-content: space-between; align-items: center; }
  .group-header .label { font-weight: 600; }
  .group-header .person { color: var(--accent); }
  .thumbs { display: flex; overflow-x: auto; gap: 2px; padding: 2px; }
  .thumbs img { height: 100px; min-width: 70px; object-fit: cover; flex-shrink: 0; }
  .thumbs img.best { outline: 3px solid var(--best); outline-offset: -3px; }
  .group-footer { padding: 0.4rem 0.8rem; font-size: 0.75rem; opacity: 0.6;
                  display: flex; gap: 0.5rem; flex-wrap: wrap; }
  .group-footer span { background: #333; padding: 2px 6px; border-radius: 3px; }

  /* Expanded detail view */
  .overlay { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.85);
             z-index: 100; overflow-y: auto; }
  .overlay.show { display: block; }
  .detail { max-width: 1100px; margin: 2rem auto; background: var(--card);
            border-radius: 8px; padding: 1.5rem; }
  .detail h2 { margin-bottom: 1rem; }
  .detail-photos { display: flex; flex-wrap: wrap; gap: 0.8rem; margin-bottom: 1rem; }
  .detail-photo { text-align: center; position: relative; }
  .detail-photo img { height: 180px; border-radius: 4px; object-fit: cover; cursor: pointer; }
  .detail-photo.is-best img { outline: 4px solid var(--best); }
  .detail-photo .badge { position: absolute; top: 4px; right: 4px; background: var(--best);
                         color: #fff; font-size: 0.7rem; padding: 2px 6px; border-radius: 3px; }
  .detail-photo .photo-actions { display: none; position: absolute; bottom: 24px; left: 50%;
                                 transform: translateX(-50%); display: flex; gap: 4px;
                                 opacity: 0; transition: opacity 0.15s; }
  .detail-photo:hover .photo-actions { opacity: 1; }
  .photo-actions button, .photo-actions a { background: var(--accent); color: #fff; border: none;
                padding: 4px 8px; border-radius: 3px; cursor: pointer; font-size: 0.7rem;
                text-decoration: none; white-space: nowrap; }
  .photo-actions a { background: #555; }
  .meta-table { width: 100%; border-collapse: collapse; font-size: 0.8rem; margin-top: 1rem;
                overflow-x: auto; display: block; }
  .meta-table th, .meta-table td { padding: 4px 8px; text-align: left; border-bottom: 1px solid #333;
                                    white-space: nowrap; }
  .meta-table th { color: var(--accent); position: sticky; top: 0; background: var(--card); }
  .actions-list { margin-top: 0.5rem; }
  .actions-list span { background: var(--best); color: #fff; padding: 2px 8px;
                       border-radius: 3px; font-size: 0.75rem; margin-right: 4px; }
  .close-btn { position: fixed; top: 1rem; right: 1.5rem; z-index: 110;
               background: var(--danger); color: #fff; border: none; width: 36px; height: 36px;
               border-radius: 50%; cursor: pointer; font-size: 1.2rem; }

  /* Full-size photo lightbox */
  .lightbox { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.95);
              z-index: 200; justify-content: center; align-items: center; cursor: zoom-out; }
  .lightbox.show { display: flex; }
  .lightbox img { max-width: 95vw; max-height: 95vh; object-fit: contain; }
  .lightbox .lb-close { position: fixed; top: 1rem; right: 1.5rem; background: var(--danger);
                        color: #fff; border: none; width: 36px; height: 36px; border-radius: 50%;
                        cursor: pointer; font-size: 1.2rem; z-index: 210; }
  .lightbox .lb-download { position: fixed; bottom: 1.5rem; right: 1.5rem; background: var(--accent);
                           color: #fff; border: none; padding: 8px 16px; border-radius: 4px;
                           cursor: pointer; font-size: 0.85rem; text-decoration: none; z-index: 210; }
  .lightbox .lb-nav { position: fixed; top: 50%; transform: translateY(-50%); background: rgba(255,255,255,0.15);
                      color: #fff; border: none; width: 48px; height: 64px; border-radius: 4px;
                      cursor: pointer; font-size: 1.6rem; z-index: 210; display: none;
                      transition: background 0.15s; user-select: none; }
  .lightbox .lb-nav:hover { background: rgba(255,255,255,0.35); }
  .lightbox.has-nav .lb-nav { display: flex; align-items: center; justify-content: center; }
  .lightbox .lb-prev { left: 0.75rem; }
  .lightbox .lb-next { right: 0.75rem; }
  .lightbox .lb-counter { position: fixed; top: 1rem; left: 50%; transform: translateX(-50%);
                          color: rgba(255,255,255,0.7); font-size: 0.85rem; z-index: 210;
                          background: rgba(0,0,0,0.4); padding: 3px 10px; border-radius: 12px;
                          display: none; pointer-events: none; }
  .lightbox.has-nav .lb-counter { display: block; }

  /* Bulk bar */
  .bulk-bar { display: none; position: fixed; bottom: 0; left: 0; right: 0;
              background: var(--card); border-top: 2px solid var(--accent); padding: 0.8rem 2rem;
              z-index: 50; }
  .bulk-bar.show { display: flex; align-items: center; gap: 0.8rem; flex-wrap: wrap; }
  .bulk-bar button { padding: 0.5rem 1rem; border: none; border-radius: 4px; cursor: pointer;
                     font-size: 0.85rem; }
  .btn-archive { background: var(--warn); color: #fff; }
  .btn-delete { background: var(--danger); color: #fff; }
  .btn-discard { background: #8e44ad; color: #fff; }
  .btn-cancel { background: #555; color: #fff; }
  .bulk-bar .sep { border-left: 1px solid #555; height: 24px; }

  /* Tab bar */
  .tab-bar { display: flex; gap: 0; background: var(--card); border-bottom: 1px solid #333; }
  .tab-bar button { padding: 0.6rem 1.5rem; border: none; background: transparent; color: var(--text);
                    cursor: pointer; font-size: 0.9rem; border-bottom: 2px solid transparent;
                    opacity: 0.6; transition: all 0.15s; }
  .tab-bar button.active { border-bottom-color: var(--accent); opacity: 1; font-weight: 600; }
  .tab-bar button:hover { opacity: 0.9; }

  /* People view */
  .people-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(160px, 1fr));
                 gap: 1rem; padding: 1.5rem 2rem; }
  .person-card { background: var(--card); border-radius: 8px; overflow: hidden; cursor: pointer;
                 transition: transform 0.15s; border: 2px solid transparent; text-align: center; }
  .person-card:hover { transform: translateY(-2px); border-color: var(--accent); }
  .person-card img { width: 100%; height: 160px; object-fit: cover; }
  .person-card .person-info { padding: 0.5rem; }
  .person-card .person-name { font-weight: 600; font-size: 0.9rem; display: flex; align-items: center; gap: 0.3rem; justify-content: center; }
  .person-card .person-fav { color: gold; font-size: 0.9rem; }
  .person-card .person-count { font-size: 0.75rem; opacity: 0.6; }
  .person-photos { padding: 1.5rem 2rem; }
  .person-photos h3 { margin-bottom: 1rem; }
  .person-photos .back-btn { background: var(--accent); color: #fff; border: none; padding: 0.4rem 1rem;
                              border-radius: 4px; cursor: pointer; margin-bottom: 1rem; font-size: 0.85rem; }
  .person-photo-grid { display: grid; grid-template-columns: repeat(auto-fill, minmax(140px, 1fr));
                       gap: 0.5rem; }
  .person-photo-grid img { width: 100%; height: 140px; object-fit: cover; border-radius: 4px;
                           cursor: pointer; }

  /* Toast notification */
  .toast { position: fixed; bottom: 5rem; left: 50%; transform: translateX(-50%);
           background: var(--card); border: 1px solid var(--accent); padding: 0.6rem 1.2rem;
           border-radius: 6px; font-size: 0.85rem; z-index: 300; display: none; }
  .toast.show { display: block; }

  /* Merge / reprocess bulk bar buttons */
  .btn-merge { background: #2980b9; color: #fff; }
  .btn-reprocess { background: #16a085; color: #fff; }
  .btn-download-fullres { background: #d35400; color: #fff; }

  /* Reprocess modal */
  .modal { display: none; position: fixed; inset: 0; background: rgba(0,0,0,0.85);
           z-index: 150; justify-content: center; align-items: center; }
  .modal.show { display: flex; }
  .modal-box { background: var(--card); border-radius: 8px; padding: 1.5rem;
               max-width: 420px; width: 90%; }
  .modal-box h3 { margin-bottom: 1rem; font-size: 1.1rem; }
  .radio-group { display: flex; flex-direction: column; gap: 0.5rem; margin-bottom: 1.2rem; }
  .radio-group label { cursor: pointer; display: flex; align-items: center; gap: 0.5rem;
                       padding: 0.4rem 0.6rem; border-radius: 4px; }
  .radio-group label:hover { background: #333; }
  .modal-actions { display: flex; gap: 0.5rem; justify-content: flex-end; }

  /* Photo selection checkboxes in detail view (for split) */
  .photo-checkbox { position: absolute; top: 4px; left: 4px; width: 18px; height: 18px;
                    cursor: pointer; z-index: 5; accent-color: var(--accent); }
  .split-bar { margin-top: 0.8rem; display: none; align-items: center; gap: 0.8rem; }
  .split-bar.show { display: flex; }
  .btn-split { background: #8e44ad; color: #fff; border: none; padding: 0.5rem 1rem;
               border-radius: 4px; cursor: pointer; font-size: 0.85rem; }
</style>
</head>
<body>

<header>
  <h1>Photo Organizer Viewer</h1>
  <div class="stats" id="stats"></div>
</header>

<div class="tab-bar">
  <button class="active" id="tabGroups" onclick="switchTab('groups')">Groups</button>
  <button id="tabPeople" onclick="switchTab('people')">People</button>
</div>

<div id="groupsView">
  <div class="controls">
    <select id="reportSelect" style="padding:0.4rem;border-radius:4px;border:1px solid #555;background:#222;color:var(--text);"></select>
    <input type="text" id="search" placeholder="Filter by person, filename...">
    <label><input type="checkbox" id="bulkMode"> Bulk select</label>
  </div>
  <div class="grid" id="grid"></div>
</div>

<div id="peopleView" style="display:none;">
  <div class="people-grid" id="peopleGrid"></div>
  <div class="person-photos" id="personPhotos" style="display:none;"></div>
</div>

<div class="overlay" id="overlay">
  <button class="close-btn" id="closeBtn">&times;</button>
  <div class="detail" id="detail"></div>
</div>

<div class="lightbox" id="lightbox">
  <button class="lb-close" id="lbClose">&times;</button>
  <button class="lb-nav lb-prev" id="lbPrev" onclick="lbNavigate(-1)">&#8592;</button>
  <img id="lbImg" src="">
  <button class="lb-nav lb-next" id="lbNext" onclick="lbNavigate(1)">&#8594;</button>
  <span class="lb-counter" id="lbCounter"></span>
  <a class="lb-download" id="lbDownload" href="#" download>Download Full</a>
</div>

<div class="bulk-bar" id="bulkBar">
  <span id="bulkCount">0 selected</span>
  <div class="sep"></div>
  <button class="btn-archive" id="bulkArchive">Archive non-best</button>
  <button class="btn-delete" id="bulkDelete">Delete non-best</button>
  <button class="btn-discard" id="bulkDiscard">Discard changes</button>
  <div class="sep"></div>
  <button class="btn-merge" id="bulkMerge" style="display:none" onclick="mergeGroups()">Merge groups</button>
  <button class="btn-reprocess" id="bulkReprocess" onclick="showReprocessModal()">Reprocess...</button>
  <button class="btn-download-fullres" id="bulkDownloadFullRes">Download Full-Res</button>
  <div class="sep"></div>
  <button class="btn-cancel" id="bulkCancel">Cancel</button>
</div>

<!-- Reprocess modal -->
<div class="modal" id="reprocessModal">
  <div class="modal-box">
    <h3>Reprocess: Pick Best Photo By</h3>
    <div class="radio-group">
      <label><input type="radio" name="criteria" value="filesize" checked> Largest file size</label>
      <label><input type="radio" name="criteria" value="dimensions"> Largest dimensions (resolution)</label>
      <label><input type="radio" name="criteria" value="date_oldest"> Oldest date (first in burst)</label>
      <label><input type="radio" name="criteria" value="date_newest"> Newest date (last in burst)</label>
    </div>
    <div class="modal-actions">
      <button class="btn-cancel" style="padding:0.5rem 1rem;border:none;border-radius:4px;cursor:pointer"
              onclick="document.getElementById('reprocessModal').classList.remove('show')">Cancel</button>
      <button style="background:var(--accent);color:#fff;border:none;padding:0.5rem 1rem;border-radius:4px;cursor:pointer"
              onclick="reprocessGroups()">Apply to Selected</button>
    </div>
  </div>
</div>

<div class="toast" id="toast"></div>

<script>
function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}

let report = null;
let selectedGroups = new Set();
let currentReportFile = null;

function toast(msg, ms) {
  const el = document.getElementById('toast');
  el.textContent = msg;
  el.classList.add('show');
  setTimeout(() => el.classList.remove('show'), ms || 3000);
}

async function loadReportList() {
  try {
    const resp = await fetch('/api/reports');
    const reports = await resp.json();
    const sel = document.getElementById('reportSelect');
    sel.innerHTML = '<option value="">Current report</option>';
    reports.forEach(r => {
      const opt = document.createElement('option');
      opt.value = r.filename;
      const date = r.generated_at ? r.generated_at.replace('T', ' ').substring(0, 19) : r.filename;
      const summary = r.settings_summary
        ? ` (t=${r.settings_summary.threshold || '?'}, ${r.total_groups || 0} groups)`
        : '';
      opt.textContent = date + summary;
      sel.appendChild(opt);
    });
    sel.onchange = async () => {
      currentReportFile = sel.value;
      await load();
    };
  } catch(e) { /* reports dir may not exist */ }
}

async function load() {
  let url = '/api/report';
  if (currentReportFile) {
    url = '/api/report/' + currentReportFile;
  }
  const resp = await fetch(url);
  report = await resp.json();
  render();
}

function render() {
  const meta = report.metadata || {};
  const settings = report.settings || {};
  let statsText = `${meta.total_groups || 0} groups | ${meta.total_photos || 0} photos | ` +
    `threshold: ${settings.similarity_threshold || meta.similarity_threshold || '?'}`;
  if (settings.limit) statsText += ` | limit: ${settings.limit}`;
  if (settings.source_type) statsText += ` | ${settings.source_type}`;
  statsText += ` | ${meta.generated_at || ''}`;
  document.getElementById('stats').textContent = statsText;

  const filter = document.getElementById('search').value.toLowerCase();
  const grid = document.getElementById('grid');
  grid.innerHTML = '';

  (report.groups || []).forEach(g => {
    const searchable = [
      g.person_name || '',
      ...g.photos.map(p => p.filename || '')
    ].join(' ').toLowerCase();
    if (filter && !searchable.includes(filter)) return;

    const card = document.createElement('div');
    card.className = 'group-card' + (selectedGroups.has(g.group_index) ? ' selected' : '');
    card.onclick = (e) => handleCardClick(e, g);

    card.innerHTML = `
      <div class="group-header">
        <span class="label">Group ${g.group_index} (${g.photo_count} photos)</span>
        ${g.person_name ? `<span class="person">${esc(g.person_name)}</span>` : ''}
      </div>
      <div class="thumbs">
        ${g.photos.map(p => `<img src="/api/thumbnail/${esc(p.asset_id)}"
          class="${p.is_best ? 'best' : ''}"
          alt="${esc(p.filename || '')}"
          loading="lazy">`).join('')}
      </div>
      <div class="group-footer">
        ${g.actions_taken.map(a => `<span>${esc(a)}</span>`).join('')}
      </div>`;
    grid.appendChild(card);
  });
}

function handleCardClick(e, group) {
  if (document.getElementById('bulkMode').checked) {
    if (selectedGroups.has(group.group_index)) {
      selectedGroups.delete(group.group_index);
    } else {
      selectedGroups.add(group.group_index);
    }
    document.getElementById('bulkCount').textContent = selectedGroups.size + ' selected';
    document.getElementById('bulkBar').classList.toggle('show', selectedGroups.size > 0);
    // Show merge button only when 2+ groups selected
    document.getElementById('bulkMerge').style.display = selectedGroups.size >= 2 ? '' : 'none';
    render();
    return;
  }
  showDetail(group);
}

function showDetail(g) {
  const detail = document.getElementById('detail');

  // Dynamically discover metadata columns from the photos
  const skipKeys = new Set(['id','asset_id','filename','is_best','hash']);
  const metaKeysSet = new Set();
  g.photos.forEach(p => {
    Object.keys(p).forEach(k => { if (!skipKeys.has(k)) metaKeysSet.add(k); });
  });
  // Sort: exif fields first (alphabetical), then others
  const metaKeys = Array.from(metaKeysSet).sort((a,b) => {
    const ae = a.startsWith('exif_'), be = b.startsWith('exif_');
    if (ae && !be) return -1;
    if (!ae && be) return 1;
    return a.localeCompare(b);
  });

  // Nice display names for common keys
  const labels = {
    'exif_make': 'Make', 'exif_model': 'Model', 'exif_dateTimeOriginal': 'Date/Time',
    'exif_fNumber': 'f/', 'exif_exposureTime': 'Shutter', 'exif_iso': 'ISO',
    'exif_focalLength': 'Focal', 'exif_lensModel': 'Lens',
    'exif_exifImageWidth': 'Width', 'exif_exifImageHeight': 'Height',
    'exif_fileSizeInByte': 'Size (bytes)', 'filesize': 'File Size',
    'dimensions': 'Dimensions', 'shake_score': 'Shake (lower = steadier)',
  };

  const _lbPhotosData = g.photos.map(p => ({assetId: p.asset_id, filename: p.filename || p.id}));
  const _lbList = JSON.stringify(_lbPhotosData).replace(/"/g, '&quot;');
  let photosHtml = g.photos.map(p => `
    <div class="detail-photo ${p.is_best ? 'is-best' : ''}">
      <input type="checkbox" class="photo-checkbox" value="${esc(p.asset_id)}"
             onchange="updateSplitBtn(${g.group_index})">
      <img src="/api/preview/${esc(p.asset_id)}" alt="${esc(p.filename)}"
           onclick="openLightbox('${esc(p.asset_id)}', '${esc(p.filename || p.id)}', ${_lbList})">
      ${p.is_best ? '<span class="badge">BEST</span>' : ''}
      <div class="photo-actions">
        ${!p.is_best ? `<button onclick="setBest(event, ${g.group_index}, '${esc(p.asset_id)}')">Set Best</button>` : ''}
        <a href="/api/full/${esc(p.asset_id)}" target="_blank" onclick="event.stopPropagation()">Full</a>
      </div>
      <div style="font-size:0.75rem;margin-top:4px">${esc(p.filename || p.id)}</div>
    </div>`).join('');

  let metaRows = '<tr><th>Photo</th>' + metaKeys.map(h =>
    `<th>${esc(labels[h] || h.replace('exif_',''))}</th>`).join('') + '</tr>';
  g.photos.forEach(p => {
    metaRows += '<tr><td>' + esc(p.filename || p.id) + (p.is_best ? ' *' : '') + '</td>';
    metaKeys.forEach(k => {
      let v = p[k];
      if (v !== undefined && v !== null && v !== '') {
        // Format file sizes
        if ((k === 'filesize' || k === 'exif_fileSizeInByte') && !isNaN(v)) {
          v = (Number(v) / 1024 / 1024).toFixed(1) + ' MB';
        }
        metaRows += `<td>${esc(v)}</td>`;
      } else {
        metaRows += '<td>-</td>';
      }
    });
    metaRows += '</tr>';
  });

  detail.innerHTML = `
    <h2>Group ${g.group_index}${g.person_name ? ' &mdash; ' + esc(g.person_name) : ''}</h2>
    <div class="detail-photos">${photosHtml}</div>
    <div class="split-bar" id="splitBar">
      <button class="btn-split" onclick="splitSelectedPhotos(${g.group_index})">Split selected to new group</button>
      <span id="splitCount" style="font-size:0.8rem;opacity:0.7"></span>
    </div>
    <div style="margin-top:0.8rem;display:flex;gap:0.8rem;align-items:center;flex-wrap:wrap;padding:0.5rem;background:rgba(255,255,255,0.05);border-radius:6px;">
      <span style="font-size:0.82rem;font-weight:600;opacity:0.8">Reprocess:</span>
      <label style="font-size:0.8rem;cursor:pointer"><input type="checkbox" id="rpML" checked> ML Quality</label>
      <label style="font-size:0.8rem;cursor:pointer"><input type="checkbox" id="rpFaceSwap"> Face Swap</label>
      <label style="font-size:0.8rem;cursor:pointer"><input type="checkbox" id="rpHDR"> HDR Merge</label>
      <button onclick="reprocessGroup(${g.group_index})" style="padding:0.3rem 0.8rem;font-size:0.8rem;background:#4a6fa5;color:#fff;border:none;border-radius:4px;cursor:pointer;">Run</button>
      <span id="rpStatus" style="font-size:0.75rem;opacity:0.6"></span>
    </div>
    ${g.actions_taken.includes('modified:face-swapped') ? `
    <div style="margin-top:0.5rem;display:flex;align-items:center;gap:0.8rem;">
      <button onclick="uploadToPhotos(${g.group_index})" style="padding:0.4rem 1rem;font-size:0.8rem;background:#27ae60;color:#fff;border:none;border-radius:4px;cursor:pointer;">Import face swap to Photos</button>
      <span id="uploadStatus_${g.group_index}" style="font-size:0.75rem;opacity:0.7"></span>
    </div>` : ''}
    <div style="margin-top:0.5rem;display:flex;align-items:center;gap:0.6rem;flex-wrap:wrap;padding:0.5rem;background:rgba(39,174,96,0.08);border-radius:6px;">
      <span style="font-size:0.82rem;font-weight:600;opacity:0.8">Finalize to Immich:</span>
      <select id="fzSource_${g.group_index}" style="font-size:0.8rem;">
        <option value="existing">Keep current best as-is</option>
        ${g.actions_taken.includes('modified:face-swapped') ? '<option value="face_swap">Upload face-swapped result</option>' : ''}
        ${g.actions_taken.includes('modified:hdr-merged') ? '<option value="hdr">Upload HDR-merged result</option>' : ''}
      </select>
      <select id="fzCleanup_${g.group_index}" style="font-size:0.8rem;">
        <option value="none">Leave other photos alone</option>
        <option value="archive">Archive the rest</option>
        <option value="trash">Trash the rest</option>
      </select>
      <button onclick="finalizeGroup(${g.group_index})" style="padding:0.3rem 0.8rem;font-size:0.8rem;background:#27ae60;color:#fff;border:none;border-radius:4px;cursor:pointer;">Finalize</button>
      <span id="fzStatus_${g.group_index}" style="font-size:0.75rem;opacity:0.7"></span>
    </div>
    <div class="actions-list" style="margin-top:0.5rem">Actions: ${g.actions_taken.map(a => `<span>${esc(a)}</span>`).join('')}</div>
    <table class="meta-table">${metaRows}</table>`;

  document.getElementById('overlay').classList.add('show');
}

/* Lightbox for full-resolution photo viewing */
let _lbPhotos = [];   // [{assetId, filename}, ...]
let _lbIdx = 0;

function _lbShow(idx) {
  const p = _lbPhotos[idx];
  const img = document.getElementById('lbImg');
  const dl  = document.getElementById('lbDownload');
  img.src   = '/api/preview/' + p.assetId;
  dl.href   = '/api/full/'    + p.assetId;
  dl.download = p.filename || 'photo.jpg';
  _lbIdx = idx;
  document.getElementById('lbCounter').textContent = (idx + 1) + ' / ' + _lbPhotos.length;
}

function lbNavigate(dir) {
  if (!_lbPhotos.length) return;
  _lbShow((_lbIdx + dir + _lbPhotos.length) % _lbPhotos.length);
}

function openLightbox(assetId, filename, photos) {
  const lb = document.getElementById('lightbox');
  if (photos && photos.length > 1) {
    _lbPhotos = photos;
    _lbIdx = photos.findIndex(p => p.assetId === assetId);
    if (_lbIdx < 0) _lbIdx = 0;
    lb.classList.add('has-nav');
  } else {
    _lbPhotos = [{assetId, filename}];
    _lbIdx = 0;
    lb.classList.remove('has-nav');
  }
  _lbShow(_lbIdx);
  lb.classList.add('show');
}

document.getElementById('lbClose').onclick = (e) => {
  e.stopPropagation();
  document.getElementById('lightbox').classList.remove('show');
};
document.getElementById('lightbox').onclick = (e) => {
  const t = e.target;
  if (t === document.getElementById('lightbox') || t === document.getElementById('lbImg'))
    document.getElementById('lightbox').classList.remove('show');
};

document.getElementById('closeBtn').onclick = () => {
  document.getElementById('overlay').classList.remove('show');
};
document.getElementById('overlay').onclick = (e) => {
  if (e.target === document.getElementById('overlay'))
    document.getElementById('overlay').classList.remove('show');
};
document.addEventListener('keydown', (e) => {
  const lb = document.getElementById('lightbox');
  if (lb.classList.contains('show')) {
    if (e.key === 'ArrowLeft')  { lbNavigate(-1); return; }
    if (e.key === 'ArrowRight') { lbNavigate(1);  return; }
    if (e.key === 'Escape')     { lb.classList.remove('show'); return; }
  }
  if (e.key === 'Escape') {
    document.getElementById('overlay').classList.remove('show');
  }
});

async function setBest(event, groupIndex, assetId) {
  event.stopPropagation();
  if (!confirm('Set this photo as the new best? This updates tags and favorites in Immich.')) return;
  try {
    const resp = await fetch('/api/actions/set-best', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_index: groupIndex, asset_id: assetId})
    });
    const result = await resp.json();
    if (result.ok) {
      await load();
      toast('Best photo updated');
    } else {
      alert('Error: ' + (result.error || 'Unknown error'));
    }
  } catch(e) { alert('Request failed: ' + e); }
}

/* Bulk actions */
async function bulkAction(action) {
  const indices = Array.from(selectedGroups);
  const labels = {
    'archive-non-best': `Archive non-best photos in ${indices.length} group(s)?`,
    'delete-non-best': `Move non-best photos in ${indices.length} group(s) to the Immich trash? They can be restored from Immich's trash until it's emptied.`,
    'discard': `Discard organizer changes for ${indices.length} group(s)? This will unfavorite, unarchive, and remove tags.`,
    'download-fullres': `Download true full-resolution originals for all photos in ${indices.length} group(s)? This overwrites any lower-quality preview copies already on disk.`,
  };
  if (!confirm(labels[action] || `Run ${action} on ${indices.length} group(s)?`)) return;
  try {
    const resp = await fetch('/api/actions/bulk', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({action: action, group_indices: indices})
    });
    const result = await resp.json();
    toast(result.message || 'Done');
    selectedGroups.clear();
    document.getElementById('bulkBar').classList.remove('show');
    await load();
  } catch(e) { alert('Request failed: ' + e); }
}

document.getElementById('bulkArchive').onclick = () => bulkAction('archive-non-best');
document.getElementById('bulkDelete').onclick = () => bulkAction('delete-non-best');
document.getElementById('bulkDiscard').onclick = () => bulkAction('discard');
document.getElementById('bulkDownloadFullRes').onclick = () => bulkAction('download-fullres');

document.getElementById('bulkCancel').onclick = () => {
  selectedGroups.clear();
  document.getElementById('bulkBar').classList.remove('show');
  document.getElementById('bulkMerge').style.display = 'none';
  render();
};

/* Merge selected groups into one */
async function mergeGroups() {
  const indices = Array.from(selectedGroups);
  if (indices.length < 2) return;
  if (!confirm(`Merge ${indices.length} groups into one? The lowest-numbered group will absorb the others.`)) return;
  try {
    const resp = await fetch('/api/actions/merge-groups', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_indices: indices})
    });
    const result = await resp.json();
    if (result.ok) {
      toast('Groups merged into group ' + result.merged_index);
      selectedGroups.clear();
      document.getElementById('bulkBar').classList.remove('show');
      document.getElementById('bulkMerge').style.display = 'none';
      await load();
    } else {
      alert('Error: ' + (result.error || 'Unknown error'));
    }
  } catch(e) { alert('Request failed: ' + e); }
}

/* Reprocess modal */
function showReprocessModal() {
  if (!selectedGroups.size) return;
  document.getElementById('reprocessModal').classList.add('show');
}

async function reprocessGroups() {
  const criteria = document.querySelector('input[name="criteria"]:checked').value;
  const indices = Array.from(selectedGroups);
  document.getElementById('reprocessModal').classList.remove('show');
  try {
    const resp = await fetch('/api/actions/reprocess', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_indices: indices, criteria: criteria})
    });
    const result = await resp.json();
    if (result.ok) {
      toast(`Reprocessed ${result.updated} group(s) — best photos updated`);
      selectedGroups.clear();
      document.getElementById('bulkBar').classList.remove('show');
      document.getElementById('bulkMerge').style.display = 'none';
      await load();
    } else {
      alert('Error: ' + (result.error || 'Unknown'));
    }
  } catch(e) { alert('Request failed: ' + e); }
}

/* Split: track photo checkbox selections in detail view */
function updateSplitBtn(groupIndex) {
  const checked = document.querySelectorAll('.photo-checkbox:checked');
  const bar = document.getElementById('splitBar');
  if (bar) {
    bar.classList.toggle('show', checked.length > 0);
    const countEl = document.getElementById('splitCount');
    if (countEl) countEl.textContent = checked.length + ' photo(s) selected to split';
  }
}

async function splitSelectedPhotos(groupIndex) {
  const selectedIds = Array.from(document.querySelectorAll('.photo-checkbox:checked'))
    .map(cb => cb.value);
  if (!selectedIds.length) return;
  if (!confirm(`Split ${selectedIds.length} photo(s) into a new group?`)) return;
  try {
    const resp = await fetch('/api/actions/split-group', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_index: groupIndex, photo_asset_ids: selectedIds})
    });
    const result = await resp.json();
    if (result.ok) {
      toast('Split complete — new group ' + result.new_group_index + ' created');
      document.getElementById('overlay').classList.remove('show');
      await load();
    } else {
      alert('Error: ' + (result.error || 'Unknown'));
    }
  } catch(e) { alert('Request failed: ' + e); }
}

async function reprocessGroup(groupIndex) {
  const status = document.getElementById('rpStatus');
  if (status) status.textContent = 'Running\u2026';
  const resp = await fetch('/api/actions/reprocess-group', {
    method: 'POST',
    headers: {'Content-Type': 'application/json'},
    body: JSON.stringify({
      group_index: groupIndex,
      run_ml_quality: document.getElementById('rpML')?.checked ?? true,
      run_face_swap: document.getElementById('rpFaceSwap')?.checked ?? false,
      run_hdr: document.getElementById('rpHDR')?.checked ?? false,
    })
  });
  const result = await resp.json();
  if (result.ok) {
    if (status) status.textContent = 'Done' + (result.face_swap_saved ? ' \u00b7 face swap saved' : '') + (result.hdr_saved ? ' \u00b7 HDR saved' : '');
    await load();
    showDetail((report.groups || []).find(g => g.group_index === groupIndex));
  } else {
    if (status) status.textContent = 'Error: ' + (result.error || 'unknown');
  }
}

async function uploadToPhotos(groupIndex) {
  const statusEl = document.getElementById('uploadStatus_' + groupIndex);
  if (statusEl) statusEl.textContent = 'Importing\u2026';
  try {
    const resp = await fetch('/api/actions/upload-to-photos', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_index: groupIndex})
    });
    const result = await resp.json();
    if (result.ok) {
      if (statusEl) statusEl.textContent = result.message || 'Imported!';
      toast('Imported face swap into Photos');
    } else {
      if (statusEl) statusEl.textContent = 'Error: ' + (result.error || 'unknown');
      alert('Upload failed: ' + (result.error || 'Unknown error'));
    }
  } catch(e) {
    if (statusEl) statusEl.textContent = 'Error';
    alert('Request failed: ' + e);
  }
}

async function finalizeGroup(groupIndex) {
  const source = document.getElementById('fzSource_' + groupIndex)?.value ?? 'existing';
  const cleanup = document.getElementById('fzCleanup_' + groupIndex)?.value ?? 'none';
  const statusEl = document.getElementById('fzStatus_' + groupIndex);

  const cleanupWarning = {
    trash: 'Trash the rest of this group’s photos in Immich? Recoverable from Immich’s trash until emptied.',
    archive: 'Archive the rest of this group’s photos in Immich?',
    none: null,
  }[cleanup];
  if (cleanupWarning && !confirm(cleanupWarning)) return;

  if (statusEl) statusEl.textContent = 'Finalizing…';
  try {
    const resp = await fetch('/api/actions/finalize-group', {
      method: 'POST',
      headers: {'Content-Type': 'application/json'},
      body: JSON.stringify({group_index: groupIndex, source, cleanup})
    });
    const result = await resp.json();
    if (result.ok) {
      const msg = result.uploaded
        ? `Uploaded as new best (${result.cleanup_count} other photo(s) ${cleanup === 'none' ? 'left alone' : cleanup + 'd'})`
        : `Best confirmed (${result.cleanup_count} other photo(s) ${cleanup === 'none' ? 'left alone' : cleanup + 'd'})`;
      if (statusEl) statusEl.textContent = msg;
      toast('Group finalized');
      await load();
      showDetail((report.groups || []).find(g => g.group_index === groupIndex));
    } else {
      if (statusEl) statusEl.textContent = 'Error: ' + (result.error || 'unknown');
      alert('Finalize failed: ' + (result.error || 'Unknown error'));
    }
  } catch(e) {
    if (statusEl) statusEl.textContent = 'Error';
    alert('Request failed: ' + e);
  }
}

document.getElementById('search').oninput = render;
document.getElementById('bulkMode').onchange = () => {
  if (!document.getElementById('bulkMode').checked) {
    selectedGroups.clear();
    document.getElementById('bulkBar').classList.remove('show');
    render();
  }
};

/* Tab switching */
function switchTab(tab) {
  document.getElementById('tabGroups').classList.toggle('active', tab === 'groups');
  document.getElementById('tabPeople').classList.toggle('active', tab === 'people');
  document.getElementById('groupsView').style.display = tab === 'groups' ? '' : 'none';
  document.getElementById('peopleView').style.display = tab === 'people' ? '' : 'none';
  if (tab === 'people') loadPeople();
}

/* People view */
let peopleCache = null;

async function loadPeople() {
  const grid = document.getElementById('peopleGrid');
  const photos = document.getElementById('personPhotos');
  photos.style.display = 'none';
  grid.style.display = '';

  if (!peopleCache) {
    grid.innerHTML = '<div style="padding:2rem;opacity:0.6">Loading people...</div>';
    try {
      const resp = await fetch('/api/people');
      const raw = await resp.json();
      if (raw.error) {
        grid.innerHTML = `<div style="padding:2rem;color:var(--danger)">${esc(raw.error)}</div>`;
        return;
      }
      // Deduplicate by id on the client side as a safety net
      const seen = new Set();
      peopleCache = raw.filter(p => { if (seen.has(p.id)) return false; seen.add(p.id); return true; });
    } catch(e) {
      grid.innerHTML = `<div style="padding:2rem;color:var(--danger)">Failed to load people: ${esc(String(e))}</div>`;
      return;
    }
  }

  grid.innerHTML = '';
  peopleCache.forEach(p => {
    const card = document.createElement('div');
    card.className = 'person-card';
    card.onclick = () => showPersonPhotos(p);
    card.innerHTML = `
      <img src="/api/people/${esc(p.id)}/thumbnail" alt="${esc(p.name)}" loading="lazy">
      <div class="person-info">
        <div class="person-name">${esc(p.name)}${p.isFavorite ? '<span class="person-fav">★</span>' : ''}</div>
        <div class="person-count">${p.assetCount ? p.assetCount + ' photo' + (p.assetCount !== 1 ? 's' : '') : '—'}</div>
      </div>`;
    grid.appendChild(card);
  });

  if (peopleCache.length === 0) {
    grid.innerHTML = '<div style="padding:2rem;opacity:0.6">No named people found in Immich</div>';
  }
}

async function showPersonPhotos(person) {
  const grid = document.getElementById('peopleGrid');
  const container = document.getElementById('personPhotos');
  grid.style.display = 'none';
  container.style.display = '';
  container.innerHTML = `
    <button class="back-btn" onclick="loadPeople()">Back to People</button>
    <h3>${esc(person.name)} (${person.assetCount} photos)</h3>
    <div style="padding:1rem 0;opacity:0.6">Loading photos...</div>`;

  try {
    const resp = await fetch('/api/people/' + person.id + '/photos');
    const photos = await resp.json();
    const lbList = JSON.stringify(photos.map(p => ({assetId: p.asset_id, filename: p.filename || p.id}))).replace(/"/g, '&quot;');
    let photoGrid = '<div class="person-photo-grid">';
    photos.forEach((p, i) => {
      photoGrid += `<img src="/api/thumbnail/${esc(p.asset_id)}" alt="${esc(p.filename || '')}"
                        loading="lazy" onclick="openLightbox('${esc(p.asset_id)}', '${esc(p.filename || p.id)}', ${lbList})">`;
    });
    photoGrid += '</div>';
    container.innerHTML = `
      <button class="back-btn" onclick="loadPeople()">Back to People</button>
      <h3>${esc(person.name)} (${photos.length} photos loaded)</h3>
      ${photoGrid}`;
  } catch(e) {
    container.innerHTML = `
      <button class="back-btn" onclick="loadPeople()">Back to People</button>
      <div style="color:var(--danger)">Failed to load photos: ${e}</div>`;
  }
}

loadReportList();
load();
</script>
</body>
</html>"""


class ViewerHandler(BaseHTTPRequestHandler):
    """HTTP request handler for the web viewer."""

    def log_message(self, format, *args):
        """Suppress default request logging."""
        pass

    def _send_json(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", len(body))
        self.end_headers()
        self.wfile.write(body)

    def _send_html(self, html):
        body = html.encode()
        self.send_response(200)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", len(body))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        self.end_headers()
        self.wfile.write(body)

    def _origin_allowed(self) -> bool:
        """
        Reject cross-origin state-changing requests.

        The server is bound to 127.0.0.1, but a browser tab on any site can
        still POST to http://127.0.0.1:PORT/. Enforce that the Origin
        (or Referer as a fallback) matches the Host we're serving on.
        """
        host = self.headers.get("Host", "")
        origin = self.headers.get("Origin")
        referer = self.headers.get("Referer")

        def _matches(url_value: str) -> bool:
            if not url_value:
                return False
            try:
                p = urlparse(url_value)
            except ValueError:
                return False
            if p.hostname not in ("127.0.0.1", "localhost"):
                return False
            if p.netloc and host and p.netloc != host:
                return False
            return True

        if origin is not None:
            return _matches(origin)
        if referer is not None:
            return _matches(referer)
        # No Origin and no Referer: browsers send Origin on cross-origin
        # POSTs, so a missing Origin from a same-origin fetch or a non-browser
        # client (curl, tests) is acceptable.
        return True

    def _send_image(self, data, content_type="image/jpeg"):
        self.send_response(200)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", len(data))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        self.wfile.write(data)

    def do_GET(self):
        parsed = urlparse(self.path)
        path = parsed.path

        if path == "/" or path == "":
            self._send_html(_FRONTEND_HTML)

        elif path == "/api/report":
            self._send_json(_load_report())

        elif path == "/api/reports":
            self._handle_list_reports()

        elif path.startswith("/api/report/"):
            filename = path[len("/api/report/"):]
            self._handle_get_report(filename)

        elif path.startswith("/api/thumbnail/"):
            asset_id = path[len("/api/thumbnail/"):]
            self._proxy_image(asset_id, "thumbnail")

        elif path.startswith("/api/preview/"):
            asset_id = path[len("/api/preview/"):]
            self._proxy_image(asset_id, "preview")

        elif path.startswith("/api/full/"):
            asset_id = path[len("/api/full/"):]
            self._proxy_full(asset_id)

        elif path == "/api/people":
            self._handle_people()

        elif path.startswith("/api/people/") and path.endswith("/thumbnail"):
            person_id = path[len("/api/people/"):-len("/thumbnail")]
            self._handle_person_thumbnail(person_id)

        elif path.startswith("/api/people/") and path.endswith("/photos"):
            person_id = path[len("/api/people/"):-len("/photos")]
            self._handle_person_photos(person_id)

        else:
            self.send_error(404)

    def _proxy_image(self, asset_id, size):
        """Proxy an Immich thumbnail/preview, with fallback to local files."""
        data = None

        # Try Immich first
        if _immich_client:
            data = _immich_client.get_asset_thumbnail(asset_id, size=size)

        # Fall back to local file if available
        if not data:
            filepath = _get_local_filepath(asset_id)
            if filepath and Path(filepath).exists():
                max_size = 250 if size == 'thumbnail' else 1440
                data = _generate_thumbnail(filepath, max_size)

        # For unsupported formats (DNG/RAW), fall back to Apple derivative thumbnail
        if not data and _apple_source:
            try:
                p = _apple_source.photosdb.get_photo(asset_id)
                if p:
                    for deriv in (p.path_derivatives or []):
                        if deriv and Path(deriv).exists():
                            data = _generate_thumbnail(deriv, 250)
                            if data:
                                break
            except Exception:
                pass

        if data:
            self._send_image(data)
        else:
            self.send_error(404, "Thumbnail not found")

    def _proxy_full(self, asset_id):
        """Proxy full-resolution download, with fallback to local files."""
        data = None

        # Try Immich first
        if _immich_client:
            data = _immich_client.download_asset(asset_id)

        # Fall back to local file if available
        if not data:
            filepath = _get_local_filepath(asset_id)
            if filepath and Path(filepath).exists():
                try:
                    data = Path(filepath).read_bytes()
                except Exception:
                    pass

        if data:
            # Detect content type from file extension
            content_type = "image/jpeg"
            filepath = _get_local_filepath(asset_id)
            if filepath:
                ext = Path(filepath).suffix.lower()
                # Raw formats browsers cannot display — fall back to Immich preview JPEG
                raw_formats = {'.dng', '.cr2', '.nef', '.arw', '.raf', '.orf', '.rw2', '.cr3'}
                if ext in raw_formats:
                    if _immich_client:
                        preview = _immich_client.get_asset_thumbnail(asset_id, size='preview')
                        if preview:
                            self._send_image(preview, content_type='image/jpeg')
                            return
                    # No preview available — serve raw bytes as octet-stream for download
                    content_type = 'application/octet-stream'
                else:
                    content_types = {
                        '.png': 'image/png', '.gif': 'image/gif',
                        '.webp': 'image/webp', '.heic': 'image/heic',
                        '.mp4': 'video/mp4', '.mov': 'video/quicktime',
                    }
                    content_type = content_types.get(ext, 'image/jpeg')
            self._send_image(data, content_type=content_type)
        else:
            self.send_error(404, "Asset not found")

    def _handle_people(self):
        """Return list of named people from Immich or Apple Photos."""
        # Apple Photos fallback
        if not _immich_client and _apple_source:
            try:
                people = _apple_source.list_people()
            except Exception as e:
                self._send_json({"error": f"Apple Photos error: {e}"}, 500)
                return
            raw = [
                {
                    "id": p['id'],
                    "name": p['name'],
                    "assetCount": p.get('photo_count', 0),
                    "isFavorite": p.get('is_favorite', False),
                    "keyPhotoUuid": p.get('key_photo_uuid'),
                }
                for p in people
            ]
            # Defensive server-side dedup by name (keeps entry with highest assetCount)
            deduped: dict = {}
            for entry in raw:
                n = entry['name']
                if n not in deduped or entry['assetCount'] > deduped[n]['assetCount']:
                    deduped[n] = entry
            result = sorted(deduped.values(), key=lambda x: x['name'].lower())
            self._send_json(result)
            return

        if not _immich_client:
            self._send_json({"error": "No people source configured"}, 503)
            return

        people = _immich_client.get_people()

        # Build photo counts per person name from the current report
        name_counts: dict = {}
        try:
            report = _load_report()
            for group in report.get('groups', []):
                pname = group.get('person_name')
                if pname:
                    name_counts[pname] = name_counts.get(pname, 0) + group.get('photo_count', 0)
        except Exception:
            pass

        result = []
        for p in people:
            name = p.get('name', '').strip()
            if not name:
                continue
            result.append({
                "id": p.get('id'),
                "name": name,
                "thumbnailPath": p.get('thumbnailPath', ''),
                "assetCount": name_counts.get(name, p.get('assetCount', 0)),
                "isFavorite": p.get('isFavorite', False),
            })
        result.sort(key=lambda x: x['name'].lower())
        self._send_json(result)

    def _handle_person_thumbnail(self, person_id):
        """Proxy person face thumbnail from Immich or Apple Photos."""
        # Apple Photos fallback: person_id is the person's name
        if not _immich_client and _apple_source:
            try:
                from urllib.parse import unquote
                name = unquote(person_id)
                for person in _apple_source.photosdb.person_info:
                    if person.name == name and person.keyphoto:
                        kp = person.keyphoto
                        local_path = kp.path if kp.path else None
                        if local_path and Path(local_path).exists():
                            data = _generate_thumbnail(local_path, 250)
                            if data:
                                self._send_image(data)
                                return
            except Exception:
                pass
            self.send_error(404, "Person thumbnail not found")
            return

        if not _immich_client:
            self.send_error(503, "No people source configured")
            return
        data = _immich_client.get_person_thumbnail(person_id)
        if data:
            self._send_image(data)
        else:
            self.send_error(404, "Person thumbnail not found")

    def _handle_person_photos(self, person_id):
        """Return photo list for a specific person."""
        # Apple Photos fallback: person_id is the person's name
        if not _immich_client and _apple_source:
            try:
                from urllib.parse import unquote
                name = unquote(person_id)
                photos = _apple_source.list_photos_by_person(name, limit=200)
                result = [
                    {
                        "id": p.id,
                        "asset_id": p.id,
                        "filename": p.metadata.get('filename', ''),
                    }
                    for p in photos
                ]
                self._send_json(result)
            except Exception as e:
                self._send_json({"error": str(e)}, 500)
            return

        if not _immich_client:
            self._send_json({"error": "No people source configured"}, 503)
            return
        assets = _immich_client.get_person_assets(person_id, limit=200)
        result = []
        for a in assets:
            result.append({
                "id": a.id,
                "asset_id": a.id,
                "filename": a.original_file_name,
            })
        self._send_json(result)

    def _handle_list_reports(self):
        """List all report files in the reports directory."""
        reports = []
        report_dir = Path(_report_dir) if _report_dir else Path("reports")
        if report_dir.is_dir():
            for f in sorted(report_dir.glob("report_*.json"), reverse=True):
                try:
                    with open(f) as fh:
                        data = json.load(fh)
                    meta = data.get("metadata", {})
                    settings = data.get("settings", {})
                    reports.append({
                        "filename": f.name,
                        "generated_at": meta.get("generated_at", ""),
                        "total_groups": meta.get("total_groups", 0),
                        "total_photos": meta.get("total_photos", 0),
                        "settings_summary": {
                            "source_type": settings.get("source_type", ""),
                            "threshold": settings.get("similarity_threshold", ""),
                            "limit": settings.get("limit"),
                        },
                    })
                except Exception:
                    reports.append({"filename": f.name, "error": "Could not parse"})
        self._send_json(reports)

    def _handle_get_report(self, filename):
        """Serve a specific report file from the reports directory."""
        report_dir = Path(_report_dir) if _report_dir else Path("reports")
        report_file = report_dir / filename
        # Prevent path traversal
        try:
            report_file.resolve().relative_to(report_dir.resolve())
        except ValueError:
            self.send_error(403, "Forbidden")
            return
        if not report_file.exists():
            self.send_error(404, "Report not found")
            return
        try:
            with open(report_file) as f:
                data = json.load(f)
            self._send_json(data)
        except Exception as e:
            self._send_json({"error": str(e)}, 500)

    def do_POST(self):
        if not self._origin_allowed():
            self.send_error(403, "Cross-origin request rejected")
            return

        parsed = urlparse(self.path)
        path = parsed.path

        try:
            content_length = int(self.headers.get("Content-Length", 0))
            body = json.loads(self.rfile.read(content_length)) if content_length else {}
        except (ValueError, json.JSONDecodeError) as e:
            self._send_json({"ok": False, "error": f"Malformed request body: {e}"}, 400)
            return

        if path == "/api/actions/set-best":
            self._handle_set_best(body)
        elif path == "/api/actions/bulk":
            self._handle_bulk(body)
        elif path == "/api/actions/merge-groups":
            self._handle_merge_groups(body)
        elif path == "/api/actions/split-group":
            self._handle_split_group(body)
        elif path == "/api/actions/reprocess":
            self._handle_reprocess(body)
        elif path == "/api/actions/reprocess-group":
            self._handle_reprocess_group(body)
        elif path == "/api/actions/finalize-group":
            self._handle_finalize_group(body)
        elif path == "/api/actions/upload-to-photos":
            self._handle_upload_to_photos(body)
        else:
            self.send_error(404)

    def _handle_set_best(self, body):
        """Change the best photo for a group."""
        group_index = body.get("group_index")
        new_best_id = body.get("asset_id")

        if not _immich_client:
            self._send_json({"ok": False, "error": "No Immich client"}, 503)
            return

        report = _load_report()
        group = None
        for g in report.get("groups", []):
            if g["group_index"] == group_index:
                group = g
                break

        if not group:
            self._send_json({"ok": False, "error": "Group not found"}, 404)
            return

        if not any(p["asset_id"] == new_best_id for p in group["photos"]):
            self._send_json({"ok": False, "error": "asset_id is not a member of this group"}, 400)
            return

        old_best_id = group["best_photo"]["asset_id"]

        # Update tags: add best to new, add non-best to old
        best_tag_id = _immich_client.get_or_create_tag("photo-organizer/best")
        non_best_tag_id = _immich_client.get_or_create_tag("photo-organizer/non-best")

        if best_tag_id:
            _immich_client.tag_assets_by_tag_id(best_tag_id, [new_best_id])
        if non_best_tag_id:
            _immich_client.tag_assets_by_tag_id(non_best_tag_id, [old_best_id])

        # Update favorites
        _immich_client.update_asset(old_best_id, is_favorite=False)
        _immich_client.update_asset(new_best_id, is_favorite=True)

        # Update the report file
        group["best_photo"] = {
            "id": new_best_id, "asset_id": new_best_id,
            "filename": next((p["filename"] for p in group["photos"]
                              if p["asset_id"] == new_best_id), new_best_id),
        }
        for p in group["photos"]:
            p["is_best"] = (p["asset_id"] == new_best_id)

        _save_report(report)
        self._send_json({"ok": True})

    def _handle_bulk(self, body):
        """Handle bulk actions: archive-non-best, delete-non-best, discard,
        download-fullres."""
        action = body.get("action")
        indices = body.get("group_indices", [])

        if not _immich_client:
            self._send_json({"ok": False, "error": "No Immich client"}, 503)
            return

        if action == "download-fullres":
            self._handle_bulk_download_fullres(indices)
            return

        report = _load_report()
        affected = 0
        asset_count = 0
        resolved_native = 0

        for g in report.get("groups", []):
            if g["group_index"] not in indices:
                continue
            affected += 1

            best_id = g["best_photo"]["asset_id"]
            all_ids = [p["asset_id"] for p in g["photos"]]
            non_best_ids = [aid for aid in all_ids if aid != best_id]

            if action == "archive-non-best":
                if non_best_ids:
                    _immich_client.bulk_update_assets(non_best_ids, is_archived=True)
                    asset_count += len(non_best_ids)

            elif action == "delete-non-best":
                if non_best_ids:
                    duplicate_id = g.get("immich_duplicate_id")
                    if duplicate_id:
                        # Group came from Immich's own server-side duplicate
                        # detection — resolve it natively so the duplicate flag
                        # is cleared, not just the assets trashed.
                        _immich_client.resolve_duplicates([{
                            'duplicate_id': duplicate_id,
                            'keep_asset_ids': [best_id],
                            'trash_asset_ids': non_best_ids,
                        }])
                        resolved_native += 1
                    else:
                        _immich_client.bulk_delete_assets(non_best_ids, force=False)
                    asset_count += len(non_best_ids)

            elif action == "discard":
                # Unfavorite all, unarchive all
                _immich_client.bulk_update_assets(all_ids, is_favorite=False, is_archived=False)
                asset_count += len(all_ids)
                # Remove tags for this group
                group_tag_name = f"photo-organizer/group-{g['group_index']:04d}"
                for tag_name in [group_tag_name]:
                    tags = _immich_client.get_tags()
                    for t in tags:
                        # 'value' is the full hierarchical path; 'name' is leaf-only.
                        if (t.get('value') or t.get('name', '')) == tag_name:
                            _immich_client.delete_tag(t['id'])
                            break

        delete_msg = f"Trashed {asset_count} non-best photo(s) in {affected} group(s)"
        if resolved_native:
            delete_msg += f" ({resolved_native} resolved via Immich's native duplicate detection)"

        messages = {
            "archive-non-best": f"Archived {asset_count} non-best photo(s) in {affected} group(s)",
            "delete-non-best": delete_msg,
            "discard": f"Discarded changes for {affected} group(s) ({asset_count} assets unfavorited/unarchived)",
        }
        self._send_json({"ok": True, "message": messages.get(action, "Done")})

    def _handle_bulk_download_fullres(self, indices):
        """Download true full-resolution originals for every photo in the
        given groups, overwriting whatever lower-quality copy (e.g. a
        'preview' thumbnail fetched during the main run) is already on disk.
        Written to the same <output_dir>/group_NNNN/originals/ layout that
        _handle_reprocess_group looks for, so reprocessing picks them up."""
        if not _output_dir:
            self._send_json({"ok": False,
                             "error": "No output directory configured for this viewer"}, 422)
            return

        report = _load_report()
        affected = 0
        downloaded = 0
        failed = []

        for g in report.get("groups", []):
            if g["group_index"] not in indices:
                continue
            affected += 1

            orig_dir = Path(_output_dir) / f"group_{g['group_index']:04d}" / "originals"
            orig_dir.mkdir(parents=True, exist_ok=True)

            for p in g.get("photos", []):
                aid = p.get("asset_id") or p.get("id")
                if not aid:
                    continue
                filename = p.get("filename") or f"{aid}.jpg"
                data = _immich_client.download_asset(aid)
                if not data:
                    failed.append(filename)
                    continue
                (orig_dir / filename).write_bytes(data)
                downloaded += 1

        message = f"Downloaded {downloaded} full-resolution photo(s) in {affected} group(s)"
        if failed:
            shown = ", ".join(failed[:5]) + ("..." if len(failed) > 5 else "")
            message += f" ({len(failed)} failed: {shown})"

        self._send_json({"ok": True, "message": message,
                         "downloaded": downloaded, "failed": failed})

    def _handle_merge_groups(self, body):
        """Merge multiple groups into the lowest-indexed one."""
        indices = set(body.get("group_indices", []))
        if len(indices) < 2:
            self._send_json({"ok": False, "error": "Need at least 2 groups to merge"}, 400)
            return

        report = _load_report()
        groups = report.get("groups", [])

        to_merge = [g for g in groups if g["group_index"] in indices]
        if len(to_merge) < 2:
            self._send_json({"ok": False, "error": "Groups not found"}, 404)
            return

        # Sort so we merge into the lowest-indexed group
        to_merge.sort(key=lambda g: g["group_index"])
        primary = to_merge[0]
        merged_index = primary["group_index"]

        # Combine all photos into primary; keep primary's current best
        current_best_id = primary["best_photo"]["asset_id"]
        all_photos = list(primary["photos"])
        merged_actions = set(primary["actions_taken"])
        for g in to_merge[1:]:
            for p in g["photos"]:
                p["is_best"] = False
                all_photos.append(p)
            merged_actions.update(g["actions_taken"])

        primary["photos"] = all_photos
        primary["photo_count"] = len(all_photos)
        primary["actions_taken"] = list(merged_actions)
        for p in primary["photos"]:
            p["is_best"] = (p["asset_id"] == current_best_id)

        # Remove the absorbed groups
        absorbed = {g["group_index"] for g in to_merge[1:]}
        report["groups"] = [g for g in groups if g["group_index"] not in absorbed]
        report.setdefault("metadata", {})["total_groups"] = len(report["groups"])

        _save_report(report)
        self._send_json({"ok": True, "merged_index": merged_index})

    def _handle_split_group(self, body):
        """Split selected photos out of a group into a new group."""
        group_index = body.get("group_index")
        split_ids = set(body.get("photo_asset_ids", []))

        if not split_ids:
            self._send_json({"ok": False, "error": "No photos selected to split"}, 400)
            return

        report = _load_report()
        groups = report.get("groups", [])

        source_group = next((g for g in groups if g["group_index"] == group_index), None)
        if not source_group:
            self._send_json({"ok": False, "error": "Group not found"}, 404)
            return

        remaining = [p for p in source_group["photos"] if p["asset_id"] not in split_ids]
        new_photos = [p for p in source_group["photos"] if p["asset_id"] in split_ids]

        if not remaining:
            self._send_json({"ok": False, "error": "Cannot split: group would become empty"}, 400)
            return
        if not new_photos:
            self._send_json({"ok": False, "error": "None of the specified photos found in group"}, 404)
            return

        # Update source group
        source_group["photos"] = remaining
        source_group["photo_count"] = len(remaining)
        orig_best_id = source_group["best_photo"]["asset_id"]
        if not any(p["asset_id"] == orig_best_id for p in remaining):
            # Original best was split away — pick first remaining as new best
            remaining[0]["is_best"] = True
            for p in remaining[1:]:
                p["is_best"] = False
            source_group["best_photo"] = {
                "id": remaining[0]["asset_id"],
                "asset_id": remaining[0]["asset_id"],
                "filename": remaining[0].get("filename", remaining[0]["asset_id"]),
            }

        # Create new group
        new_index = max(g["group_index"] for g in groups) + 1
        for p in new_photos:
            p["is_best"] = False
        new_photos[0]["is_best"] = True

        new_group = {
            "group_index": new_index,
            "photo_count": len(new_photos),
            "person_name": source_group.get("person_name"),
            "best_photo": {
                "id": new_photos[0]["asset_id"],
                "asset_id": new_photos[0]["asset_id"],
                "filename": new_photos[0].get("filename", new_photos[0]["asset_id"]),
            },
            "photos": new_photos,
            "actions_taken": [f"split_from_group_{group_index}"],
        }
        report["groups"].append(new_group)
        report.setdefault("metadata", {})["total_groups"] = len(report["groups"])

        _save_report(report)
        self._send_json({"ok": True, "new_group_index": new_index})

    def _handle_reprocess(self, body):
        """Re-pick the best photo in each selected group using a given criterion."""
        indices = set(body.get("group_indices", []))
        criteria = body.get("criteria", "filesize")
        updated = 0

        report = _load_report()

        for g in report.get("groups", []):
            if g["group_index"] not in indices:
                continue

            photos = g["photos"]
            if len(photos) < 2:
                continue

            best_photo = None
            if criteria == "filesize":
                def _size(p):
                    s = p.get("filesize") or p.get("exif_fileSizeInByte", "0")
                    try:
                        return float(str(s).replace(",", ""))
                    except (ValueError, TypeError):
                        return 0.0
                best_photo = max(photos, key=_size)

            elif criteria == "dimensions":
                def _pixels(p):
                    dim = p.get("dimensions", "0x0")
                    try:
                        w, h = str(dim).split("x")
                        return int(w) * int(h)
                    except (ValueError, AttributeError):
                        return 0
                best_photo = max(photos, key=_pixels)

            elif criteria == "date_oldest":
                def _date_asc(p):
                    return str(p.get("exif_dateTimeOriginal") or p.get("exif_DateTime") or "9999")
                best_photo = min(photos, key=_date_asc)

            elif criteria == "date_newest":
                def _date_desc(p):
                    return str(p.get("exif_dateTimeOriginal") or p.get("exif_DateTime") or "")
                best_photo = max(photos, key=_date_desc)

            if best_photo:
                new_best_id = best_photo["asset_id"]
                old_best_id = g.get("best_photo", {}).get("asset_id")
                for p in photos:
                    p["is_best"] = (p["asset_id"] == new_best_id)
                g["best_photo"] = {
                    "id": new_best_id,
                    "asset_id": new_best_id,
                    "filename": best_photo.get("filename", new_best_id),
                }
                # Update Immich favorites if client is available
                if _immich_client and old_best_id and old_best_id != new_best_id:
                    _immich_client.update_asset(old_best_id, is_favorite=False)
                    _immich_client.update_asset(new_best_id, is_favorite=True)
                updated += 1

        _save_report(report)
        self._send_json({"ok": True, "updated": updated})

    def _handle_reprocess_group(self, body):
        """Re-run face-swap, HDR, and/or ML quality scoring on a single group."""
        import logging
        group_index = body.get("group_index")
        run_face_swap = body.get("run_face_swap", False)
        run_hdr = body.get("run_hdr", False)
        run_ml_quality = body.get("run_ml_quality", False)

        report = _load_report()
        group = next((g for g in report.get("groups", [])
                      if g.get("group_index") == group_index), None)
        if not group:
            self._send_json({"ok": False, "error": "Group not found"}, 404)
            return

        # Resolve local paths for each photo
        paths = {}
        for p in group.get("photos", []):
            aid = p.get("asset_id") or p.get("id")
            if not aid:
                continue
            for key in ("filepath", "local_path", "cached_path"):
                fp = p.get(key)
                if fp and Path(fp).exists():
                    paths[aid] = Path(fp)
                    break
            if aid not in paths and _output_dir:
                # Try originals folder written by download mode
                orig = Path(_output_dir) / f"group_{group_index:04d}" / "originals"
                fn = p.get("filename", "")
                if fn and (orig / fn).exists():
                    paths[aid] = orig / fn

        if not paths:
            self._send_json({"ok": False,
                             "error": "No local files found for this group. "
                                      "Run in download mode (not tag-only) to enable reprocessing."}, 422)
            return

        hdr_saved = False
        face_swap_saved = False
        ml_scores = {}
        photos = group.get("photos", [])
        new_best_id = (group.get("best_photo") or {}).get("asset_id") or \
                      next((p.get("asset_id") or p.get("id") for p in photos), None)

        # ML quality scoring
        if run_ml_quality and paths:
            try:
                sys.path.insert(0, str(Path(__file__).parent))
                from backends.ml_quality_scorer import get_quality_scorer
                scorer = get_quality_scorer(device='cpu')
                if scorer:
                    for p in photos:
                        aid = p.get("asset_id") or p.get("id")
                        if aid in paths:
                            score = scorer.score(str(paths[aid]))
                            if score is not None:
                                ml_scores[aid] = score
                    if ml_scores:
                        new_best_id = max(ml_scores, key=ml_scores.get)
            except Exception as e:
                logging.warning(f"ML quality reprocess failed: {e}")

        out_dir = Path(_output_dir) / f"group_{group_index:04d}" if _output_dir else None

        # HDR merge
        if run_hdr and len(paths) >= 2 and out_dir:
            try:
                import cv2
                from image_processing import should_merge_hdr, merge_exposures_hdr
                from photo_sources import Photo, LocalPhotoSource
                _local_source = LocalPhotoSource('.')
                mini_group = []
                for p in photos:
                    aid = p.get("asset_id") or p.get("id")
                    if aid in paths:
                        photo_obj = Photo(photo_id=aid, source='local',
                                         metadata={'filepath': str(paths[aid]),
                                                   'filename': p.get('filename', aid)})
                        photo_obj.cached_path = paths[aid]
                        try:
                            exif_meta = _local_source.get_metadata(photo_obj)
                        except Exception:
                            exif_meta = photo_obj.metadata
                        mini_group.append({'photo': photo_obj, 'metadata': exif_meta})
                if should_merge_hdr(mini_group, enable_hdr=True):
                    hdr_img = merge_exposures_hdr(mini_group, None, hdr_gamma=2.2)
                    if hdr_img is not None:
                        out_dir.mkdir(parents=True, exist_ok=True)
                        cv2.imwrite(str(out_dir / "hdr_merged_reprocessed.jpg"), hdr_img)
                        hdr_saved = True
                        acts = group.setdefault("actions_taken", [])
                        if "modified:hdr-merged" not in acts:
                            acts.append("modified:hdr-merged")
            except Exception as e:
                logging.warning(f"HDR reprocess failed: {e}")

        # Face swap
        if run_face_swap and out_dir:
            try:
                import cv2
                from image_processing import create_face_swapped_image, FACE_DETECTION_ENABLED
                from photo_sources import Photo
                if FACE_DETECTION_ENABLED:
                    mini_group = []
                    for p in photos:
                        aid = p.get("asset_id") or p.get("id")
                        if aid in paths:
                            photo_obj = Photo(photo_id=aid, source='local',
                                             metadata={'filepath': str(paths[aid]),
                                                       'filename': p.get('filename', aid)})
                            photo_obj.cached_path = paths[aid]
                            mini_group.append({'photo': photo_obj, 'metadata': {}})
                    best_path = paths.get(new_best_id)
                    if best_path and mini_group:
                        swapped = create_face_swapped_image(mini_group, best_path, enable_face_swap=True)
                        if swapped is not None:
                            out_dir.mkdir(parents=True, exist_ok=True)
                            cv2.imwrite(str(out_dir / "face_swapped_reprocessed.jpg"), swapped)
                            face_swap_saved = True
                            acts = group.setdefault("actions_taken", [])
                            if "modified:face-swapped" not in acts:
                                acts.append("modified:face-swapped")
            except Exception as e:
                logging.warning(f"Face swap reprocess failed: {e}")

        # Update best photo in report
        if new_best_id and new_best_id != (group.get("best_photo") or {}).get("asset_id"):
            for p in photos:
                p["is_best"] = (p.get("asset_id") == new_best_id or p.get("id") == new_best_id)
            best_entry = next((p for p in photos
                               if (p.get("asset_id") or p.get("id")) == new_best_id), None)
            group["best_photo"] = {
                "id": new_best_id,
                "asset_id": new_best_id,
                "filename": best_entry.get("filename", new_best_id) if best_entry else new_best_id,
            }

        _save_report(report)
        self._send_json({
            "ok": True,
            "new_best_asset_id": new_best_id,
            "hdr_saved": hdr_saved,
            "face_swap_saved": face_swap_saved,
            "ml_scores": ml_scores,
        })

    def _handle_finalize_group(self, body):
        """
        Finalize a group: optionally upload a locally-reprocessed result
        (face swap or HDR merge) to Immich as the new "best" photo, then
        archive or trash the rest of the group's photos.

        Body:
            group_index: int
            source: "face_swap" | "hdr" | "existing" — which file becomes
                the new best. "face_swap"/"hdr" upload the matching local
                reprocess output (see _handle_reprocess_group) as a new
                Immich asset. "existing" just uses whatever the report
                already marks as best (e.g. after a plain quality-score
                reprocess that didn't produce a new file) — no upload.
            cleanup: "trash" | "archive" | "none" (default "none") — what
                happens to the group's other photos afterward.
        """
        if not _immich_client:
            self._send_json({"ok": False, "error": "No Immich client"}, 503)
            return

        group_index = body.get("group_index")
        source = body.get("source", "existing")
        cleanup = body.get("cleanup", "none")

        report = _load_report()
        group = next((g for g in report.get("groups", [])
                      if g.get("group_index") == group_index), None)
        if not group:
            self._send_json({"ok": False, "error": "Group not found"}, 404)
            return

        photos = group.get("photos", [])
        old_best = group.get("best_photo") or {}
        new_best_id = old_best.get("asset_id")
        new_best_filename = old_best.get("filename", new_best_id)
        uploaded = False

        if source in ("face_swap", "hdr"):
            if not _output_dir:
                self._send_json({"ok": False, "error": "No output directory configured"}, 422)
                return
            candidates = {
                "face_swap": ["face_swapped_reprocessed.jpg", "face_swapped.jpg"],
                "hdr": ["hdr_merged_reprocessed.jpg", "hdr_merged.jpg"],
            }[source]
            group_dir = Path(_output_dir) / f"group_{group_index:04d}"
            local_path = next((group_dir / fn for fn in candidates if (group_dir / fn).exists()), None)
            if not local_path:
                self._send_json({"ok": False,
                                 "error": f"No {source} result found for this group. "
                                          f"Run reprocess first."}, 404)
                return

            # Inherit the original best photo's capture time so the upload
            # sorts correctly in the timeline instead of landing at "now".
            file_created_at = next(
                (p["exif_dateTimeOriginal"] for p in photos if p.get("exif_dateTimeOriginal")),
                None,
            ) or datetime.now(timezone.utc).isoformat()

            result = _immich_client.upload_asset(
                str(local_path), file_created_at=file_created_at,
                filename=f"group{group_index:04d}_{local_path.name}",
            )
            if not result or not result.get("id"):
                self._send_json({"ok": False, "error": "Upload to Immich failed"}, 500)
                return

            new_best_id = result["id"]
            new_best_filename = local_path.name
            uploaded = True

        elif source != "existing":
            self._send_json({"ok": False, "error": f"Unknown source '{source}'"}, 400)
            return

        if not new_best_id:
            self._send_json({"ok": False, "error": "No best photo to finalize"}, 422)
            return

        if uploaded:
            # Tag it like everything else this tool creates, so it's
            # identifiable alongside the rest.
            best_tag_id = _immich_client.get_or_create_tag("photo-organizer/best")
            if best_tag_id:
                _immich_client.tag_assets_by_tag_id(best_tag_id, [new_best_id])

        # Update the report. Original members that aren't the new best stay
        # in the list (as non-best) so the cleanup step below, and the
        # viewer, can still see what the group was built from.
        for p in photos:
            p["is_best"] = False
        if uploaded:
            photos.append({
                "id": new_best_id, "asset_id": new_best_id,
                "filename": new_best_filename, "is_best": True, "hash": None,
            })
        else:
            matched = False
            for p in photos:
                if (p.get("asset_id") or p.get("id")) == new_best_id:
                    p["is_best"] = True
                    matched = True
            if not matched:
                self._send_json({"ok": False, "error": "Best photo not found among group photos"}, 500)
                return

        group["best_photo"] = {"id": new_best_id, "asset_id": new_best_id, "filename": new_best_filename}
        if uploaded:
            acts = group.setdefault("actions_taken", [])
            if "uploaded_reprocessed" not in acts:
                acts.append("uploaded_reprocessed")

        # Clean up the rest of the group, if requested. A newly-uploaded
        # asset was never part of Immich's own duplicate detection, so it
        # can't be a "keep" id for resolve_duplicates — only use that
        # native path when the kept photo was already a real group member.
        cleanup_count = 0
        if cleanup in ("trash", "archive"):
            non_best_ids = [p["asset_id"] for p in photos if p["asset_id"] != new_best_id]
            if non_best_ids:
                if cleanup == "trash":
                    duplicate_id = group.get("immich_duplicate_id")
                    if duplicate_id and not uploaded:
                        _immich_client.resolve_duplicates([{
                            'duplicate_id': duplicate_id,
                            'keep_asset_ids': [new_best_id],
                            'trash_asset_ids': non_best_ids,
                        }])
                    else:
                        _immich_client.bulk_delete_assets(non_best_ids, force=False)
                else:
                    _immich_client.bulk_update_assets(non_best_ids, is_archived=True)
                cleanup_count = len(non_best_ids)

        _save_report(report)
        self._send_json({
            "ok": True,
            "uploaded": uploaded,
            "new_best_asset_id": new_best_id,
            "cleanup_action": cleanup,
            "cleanup_count": cleanup_count,
        })

    def _handle_upload_to_photos(self, body):
        """Import a face-swapped output file into Apple Photos."""
        if not _apple_source:
            self._send_json({"ok": False, "error": "Not running with Apple Photos source"}, 503)
            return

        group_index = body.get("group_index")
        if group_index is None:
            self._send_json({"ok": False, "error": "group_index required"}, 400)
            return

        # Look for face-swap output files in the known output locations
        face_swap_path = None
        if _output_dir:
            candidates = [
                Path(_output_dir) / f"group_{group_index:04d}" / "face_swapped.jpg",
                Path(_output_dir) / f"group_{group_index:04d}" / "face_swapped_reprocessed.jpg",
            ]
            for c in candidates:
                if c.exists():
                    face_swap_path = c
                    break

        if not face_swap_path:
            self._send_json({
                "ok": False,
                "error": "No face-swapped file found for this group. Run face swap first."
            }, 404)
            return

        try:
            sys.path.insert(0, str(Path(__file__).parent))
            from apple_actions import import_to_photos
            ok, msg = import_to_photos(str(face_swap_path), album_name="Face Swapped")
            if ok:
                self._send_json({
                    "ok": True,
                    "message": f"Imported {face_swap_path.name} into Photos (album: Face Swapped)"
                })
            else:
                self._send_json({"ok": False, "error": f"Photos import failed: {msg}"})
        except Exception as e:
            self._send_json({"ok": False, "error": str(e)}, 500)


class _ReuseAddrHTTPServer(HTTPServer):
    allow_reuse_address = True


def _bind_server(port):
    """Try to bind to port, auto-incrementing up to 10 times if in use."""
    import socket
    for p in range(port, port + 10):
        try:
            server = _ReuseAddrHTTPServer(("127.0.0.1", p), ViewerHandler)
            return server, p
        except OSError as e:
            if e.errno in (98, 48):  # Address already in use (Linux=98, macOS=48)
                continue
            raise
    raise OSError(f"Could not bind to any port in range {port}-{port + 9}")


def start_viewer_background(report_path, port=8888, immich_client=None, report_dir="reports",
                            output_dir=None, apple_source=None):
    """
    Start the web viewer server in a background daemon thread.

    Args:
        report_path: Path to the report JSON file
        port: HTTP port (default: 8080)
        immich_client: Optional ImmichClient for thumbnail proxying
        report_dir: Directory containing timestamped reports
        output_dir: Base output directory for writing HDR/face-swap files
        apple_source: Optional ApplePhotoSource for people/thumbnail serving

    Returns:
        The background thread
    """
    import threading

    global _report_path, _immich_client, _report_dir, _output_dir, _apple_source
    _report_path = str(report_path)
    _immich_client = immich_client
    _report_dir = str(report_dir)
    _output_dir = output_dir
    _apple_source = apple_source

    # Build local file cache for fallback serving
    _build_local_file_cache()

    server, bound_port = _bind_server(port)
    if bound_port != port:
        print(f"Port {port} in use, using port {bound_port}")
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    return thread


def start_viewer(report_path, port=8888, immich_client=None, report_dir="reports",
                 output_dir=None, apple_source=None):
    """
    Start the web viewer server.

    Args:
        report_path: Path to processing_report.json
        port: HTTP port (default: 8080)
        immich_client: Optional ImmichClient for thumbnail proxying and actions
        report_dir: Directory containing timestamped reports (default: reports)
        output_dir: Base output directory for writing HDR/face-swap files
        apple_source: Optional ApplePhotoSource for people/thumbnail serving
    """
    global _report_path, _immich_client, _report_dir, _output_dir, _apple_source
    _report_path = str(report_path)
    _immich_client = immich_client
    _report_dir = str(report_dir)
    _output_dir = output_dir
    _apple_source = apple_source

    if not os.path.exists(_report_path):
        print(f"Error: Report file not found: {_report_path}")
        print("Run the organizer first to generate a processing report.")
        sys.exit(1)

    # Build local file cache for fallback serving
    _build_local_file_cache()
    local_files_count = len(_local_file_cache)

    server, port = _bind_server(port)
    print(f"\nPhoto Organizer Viewer running at http://localhost:{port}")
    print(f"Report: {_report_path}")
    if _immich_client:
        print(f"Immich: {_immich_client.url} (thumbnails + full photos enabled)")
    elif local_files_count > 0:
        print(f"Local files: {local_files_count} photos with local paths (serving directly)")
    else:
        print("Note: No Immich client or local paths — thumbnails will not load")
    print("Press Ctrl+C to stop\n")

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        print("\nViewer stopped.")
        server.server_close()
