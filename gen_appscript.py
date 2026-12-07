"""Generate a bulletproof Apps Script with the data embedded (no getUi, no paste-into-A1).

Embeds both the graded CSV (message_id, intent, draft_reply) and the real audit
detail from out/audit.csv, so the delivered sheet is the actual pipeline output
rather than a re-derivation.
"""
import csv
import json
from pathlib import Path

BASE = Path(__file__).resolve().parent
SHEET_ID = "1kXmjdTC4oVvEaELTdurIJ9bYmCJZ2fldmwFbYHbvQr8"
TAGGED = BASE / "out" / "support_tagged_200.csv"
AUDIT = BASE / "out" / "audit.csv"
OUT = BASE / "apps_script_import.gs"


def load_rows(path):
    with open(path, encoding="utf-8") as f:
        return list(csv.reader(f))


# ---- graded tab: exactly message_id, intent, draft_reply ----
raw = load_rows(TAGGED)
clean = []
for r in raw:
    clean.append((r + ["", "", ""])[:3])

# ---- audit tab: the real audit.csv detail, already 9 columns ----
audit_rows = load_rows(AUDIT)

data_literal = json.dumps(clean, ensure_ascii=False)
audit_literal = json.dumps(audit_rows, ensure_ascii=False)

script = """/**
 * Pehla Kadam support-inbox automation -> Google Sheet writer.
 *
 * THIS VERSION EMBEDS THE DATA AND USES NO UI CALLS, so it works whether the
 * script is bound to the sheet OR standalone, and whether run from the editor
 * or a menu. (The previous version failed with
 *   "Cannot call SpreadsheetApp.getUi() from this context"
 * because it used alert() dialogs. getUi() is now only used inside onOpen(),
 * wrapped in try/catch, so it can never break a run.)
 *
 * HOW TO USE:
 *   1. Extensions > Apps Script.
 *   2. Delete ALL existing code, paste this whole file, click Save.
 *   3. In the function dropdown pick  writeTaggedSheet  and click Run.
 *   4. Approve the authorization prompt the first time.
 *   5. Check the sheet: a "Tagged" tab (3 columns) and an "Audit" tab appear.
 *   6. The execution log shows the result message.
 *
 * You do NOT need to paste any CSV anywhere. The data is inside this file.
 */

// Target spreadsheet. Used only if the script is not bound to a sheet.
var SHEET_ID = '%(sheet_id)s';

// ---- graded data: message_id, intent, draft_reply (200 rows + header) ----
// draft_reply is blank for 190 rows and filled for exactly 10.
var DATA = %(data)s;

// ---- audit data: message_id, intent, confidence, method, reason, rule_hit, ...
var AUDIT = %(audit)s;

function getSpreadsheet_() {
  var ss = null;
  try { ss = SpreadsheetApp.getActiveSpreadsheet(); } catch (e) {}
  if (!ss) { ss = SpreadsheetApp.openById(SHEET_ID); }
  return ss;
}

function getOrCreateSheet_(ss, name) {
  var sh = ss.getSheetByName(name);
  if (!sh) { sh = ss.insertSheet(name); }
  return sh;
}

function writeBlock_(sheet, rows) {
  var width = 0;
  for (var i = 0; i < rows.length; i++) {
    if (rows[i].length > width) { width = rows[i].length; }
  }
  var grid = [];
  for (var j = 0; j < rows.length; j++) {
    var row = rows[j].slice(0, width);
    while (row.length < width) { row.push(''); }
    grid.push(row);
  }
  sheet.clearContents();
  sheet.getRange(1, 1, grid.length, width).setValues(grid);
  sheet.setFrozenRows(1);
  sheet.autoResizeColumns(1, width);
}

function writeTaggedSheet() {
  var ss = getSpreadsheet_();
  if (!ss) {
    Logger.log('ERROR: could not open a spreadsheet. Check SHEET_ID and permissions.');
    return;
  }

  // ---- graded tab: exactly message_id, intent, draft_reply ----
  var tagged = getOrCreateSheet_(ss, 'Tagged');
  writeBlock_(tagged, DATA);

  // ---- audit tab: the real audit detail ----
  var ash = getOrCreateSheet_(ss, 'Audit');
  writeBlock_(ash, AUDIT);

  // Move "Tagged" first so it is what opens by default.
  try {
    ss.setActiveSheet(tagged);
    ss.moveActiveSheet(1);
  } catch (e) {}

  var drafted = 0;
  for (var i = 1; i < DATA.length; i++) {
    if ((DATA[i][2] || '').trim()) { drafted++; }
  }
  Logger.log('Done. Wrote ' + (DATA.length - 1) + ' messages to "Tagged" (' +
             drafted + ' with draft_reply). Audit tab has ' + (AUDIT.length - 1) +
             ' rows. Verify: Tagged A1 should be "message_id".');
  return 'OK';
}

/** Optional custom menu. Guarded: getUi() throws in standalone/editor contexts. */
function onOpen() {
  try {
    SpreadsheetApp.getUi()
      .createMenu('Pehla Kadam')
      .addItem('Write tagged sheet', 'writeTaggedSheet')
      .addToUi();
  } catch (e) {
    // getUi() unavailable here; ignore. Run writeTaggedSheet from the editor.
  }
}
""" % {"sheet_id": SHEET_ID, "data": data_literal, "audit": audit_literal}

with open(OUT, "w", encoding="utf-8") as f:
    f.write(script)

print("wrote", OUT)
print("graded rows:", len(clean), "cols:", len(clean[0]))
print("drafts:", sum(1 for r in clean[1:] if r[2].strip()))
print("audit rows:", len(audit_rows), "cols:", len(audit_rows[0]))
