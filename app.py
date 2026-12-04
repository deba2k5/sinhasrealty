import os
import pandas as pd
from flask import Flask, request, jsonify, send_from_directory, Response
from pymongo import MongoClient
import certifi
import io
import csv
from bson.objectid import ObjectId
import math
import re
from urllib.parse import unquote
from dotenv import load_dotenv
import datetime
from openpyxl.styles import Border, Side, Font
from openpyxl.worksheet.datavalidation import DataValidation
from openpyxl.utils import get_column_letter

# Load connection string from .env
load_dotenv()

app = Flask(__name__, static_folder=".")

# ==========================================
# CONFIGURATION
# ==========================================
MONGO_URI = os.getenv("MONGO_URI", "mongodb+srv://sinhasrealty:sinhasrealty@sinhasrealty.cqt4cec.mongodb.net/?appName=sinhasrealty")

# Lazy MongoDB connection — avoids crash-on-import during Render build
_client = None
_db = None
SYNC_META_COLLECTION = '_sync_metadata'

def get_db():
    global _client, _db
    if _db is None:
        _client = MongoClient(MONGO_URI, tlsCAFile=certifi.where(), serverSelectionTimeoutMS=5000)
        _db = _client['sinharealty']
    return _db


def mark_collection_updated(collection_name):
    """Persist collection update timestamps in MongoDB for cross-device sync checks."""
    try:
        get_db()[SYNC_META_COLLECTION].update_one(
            {'collection': collection_name},
            {'$set': {'updated_at': datetime.datetime.utcnow()}},
            upsert=True
        )
    except Exception as e:
        print(f"Failed to stamp sync metadata for '{collection_name}': {e}")


# ==========================================
# DAILY EDIT LOG
# Every add / edit / delete on Revenue Tracker and Reservation Details
# (including the changes sync_common_fields copies across to the other
# sheet) is written here, so the "Daily Edits" tab can show who changed
# what, which fields, and when.
# ==========================================
EDIT_LOG_COLLECTION = 'edit_log'
EDIT_LOGGED_COLLECTIONS = ('revenue_tracker', 'reservation_details')
# Audit stamps change on every save - not interesting as "what was edited".
EDIT_LOG_IGNORE_FIELDS = {'_id', 'Last Modified By', 'Last Updated'}
# Fields used to tell people which booking a log entry is about.
EDIT_LOG_LABEL_FIELDS = {
    'revenue_tracker': {'name': 'Guest Full Name', 'booking': 'Booking Ref No', 'address': 'Property Address', 'check_in': 'Check-in Date'},
    'reservation_details': {'name': 'Guest Name', 'booking': 'Reservation ID', 'address': 'Address', 'check_in': 'Check In Date'},
}
_edit_log_index_ready = False


def _sheet_label(collection_name):
    return {'revenue_tracker': 'Revenue Tracker', 'reservation_details': 'Reservation Details'}.get(collection_name, collection_name)


def _log_val(v):
    if v is None:
        return ''
    if isinstance(v, float) and math.isnan(v):
        return ''
    if isinstance(v, (datetime.datetime, datetime.date)):
        return v.isoformat()
    return str(v).strip() if not isinstance(v, (int, float, bool)) else v


def _edit_log_changes(before, after):
    """Field-by-field diff of two versions of a record."""
    before, after = before or {}, after or {}
    changes = []
    for field in list(dict.fromkeys(list(before.keys()) + list(after.keys()))):
        if field in EDIT_LOG_IGNORE_FIELDS:
            continue
        old, new = _log_val(before.get(field)), _log_val(after.get(field))
        if str(old) != str(new):
            changes.append({'field': field, 'old': old, 'new': new})
    return changes


def log_edit(collection_name, action, user, doc_id, before=None, after=None, source='manual', note=''):
    """Write one entry to the edit log. action: 'edit' | 'add' | 'delete'.
    source: 'manual' (someone used the sheet) or 'sync' (auto-copied from
    the other sheet). Never raises - logging must not break a save."""
    global _edit_log_index_ready
    if collection_name not in EDIT_LOGGED_COLLECTIONS:
        return
    try:
        if action == 'edit':
            changes = _edit_log_changes(before, after)
            if not changes:
                return
        elif action == 'add':
            changes = [c for c in _edit_log_changes({}, after) if not _blank(c['new'])]
        else:
            changes = [c for c in _edit_log_changes(before, {}) if not _blank(c['old'])]

        ref = after or before or {}
        label = EDIT_LOG_LABEL_FIELDS[collection_name]
        entry = {
            'at': datetime.datetime.utcnow(),
            'collection': collection_name,
            'action': action,
            'source': source,
            'user': (user or '').strip() or 'Unknown',
            'record_id': str(doc_id) if doc_id else '',
            'guest_name': _log_val(ref.get(label['name'])),
            'booking_ref': _log_val(ref.get(label['booking'])),
            'address': _log_val(ref.get(label['address'])),
            'check_in': _log_val(ref.get(label['check_in'])),
            'changes': changes,
            'note': note,
        }
        db_inst = get_db()
        if not _edit_log_index_ready:
            db_inst[EDIT_LOG_COLLECTION].create_index('at')
            _edit_log_index_ready = True
        db_inst[EDIT_LOG_COLLECTION].insert_one(entry)
    except Exception as e:
        print(f"Failed to write edit log for '{collection_name}': {e}")


def _request_user(data=None):
    """Who is making this request - the dashboard sends it in the
    X-User-Email header; saves also carry it in 'Last Modified By'."""
    user = request.headers.get('X-User-Email', '').strip()
    if not user and data:
        user = str(data.get('Last Modified By') or '').strip()
    return user or 'Unknown'


# Fields that mean the same thing in both Revenue Tracker and Reservation
# Details, just under different names. Keyed (revenue_tracker field,
# reservation_details field). The join key itself (Booking Ref No <->
# Reservation ID) is handled separately in sync_common_fields, not here.
SIMILAR_FIELD_MAP = [
    ('Guest Full Name', 'Guest Name'),
    ('Property Address', 'Address'),
    ('Check-in Date', 'Check In Date'),
    ('Check-out Date', 'Check Out Date'),
    ('Mobile', 'Contact No'),
    ('Email', 'Email'),
    ('Company / Employer', 'Company Name'),
    ('Purpose (Business/ Leisure)', 'Purpose of Travel'),
    ('No of Guests', 'Guests'),
    ('Monthly Rent (CHF)', 'Monthly Rent'),
    ('Total Rent Received', 'Total Rent Received'),
    ('Actual Cleaning', 'Cleaning Fee'),
    ('Cleaning Paid ', 'Cleaning Paid'),
    ('Actual Deposit', 'Deposit Amt'),
    ('Deposit Paid ', 'Deposit Paid'),
    ('Booking Channel', 'Partner'),
]

# Shared fields that are only copied into a blank on the other side, never
# overwritten. Room details are often written more fully on one sheet
# ("2.5 zi - 5th Floor - Left") than the other ("2.5"), so a normal
# push-on-save would replace the detailed value with the short one.
FILL_ONLY_FIELD_MAP = [
    ('Rooms', 'Room Specification'),
]


def _blank(v):
    return v is None or (isinstance(v, str) and v.strip() == '')


# Fields excluded when checking whether two records are "the same" - serial
# numbers and the audit trail differ between an original and its accidental
# double-save even though every real field is identical, so they'd otherwise
# stop the duplicate check from ever matching.
DUPLICATE_CHECK_EXCLUDE_FIELDS = {
    'revenue_tracker': {'_id', 'SNo', 'Last Updated', 'Last Modified By',
                        'Property ID (FK → Property Lookup)', 'SQM'},
    'reservation_details': {'_id', 'SL NO', 'Last Updated', 'Last Modified By'},
}


def find_exact_duplicate(collection_name, data, exclude_id=None):
    """Returns an existing document that matches `data` on every field
    except serial number / audit-trail fields, or None. `exclude_id` skips
    the record being saved itself when checking after an update. Skips the
    check when fewer than 2 fields actually carry content, so two freshly
    created "blank scaffold" rows (e.g. from + Add New, before either has
    been filled in - which still get a default like Currency = CHF) don't
    get collapsed into one; there's no real content to be a duplicate of yet."""
    exclude = DUPLICATE_CHECK_EXCLUDE_FIELDS.get(collection_name)
    if not exclude:
        return None
    query = {k: v for k, v in data.items() if k not in exclude}
    if not query:
        return None
    if sum(1 for v in query.values() if not _blank(v)) < 2:
        return None
    if exclude_id is not None:
        query['_id'] = {'$ne': exclude_id}
    try:
        return get_db()[collection_name].find_one(query)
    except Exception as e:
        print(f"find_exact_duplicate failed: {e}")
        return None


# Fields used to enforce the "a guest name appears at most twice" rule -
# keyed per collection since Reservation Details and Revenue Tracker name
# their guest/address/date columns differently.
NAME_DEDUPE_FIELDS = {
    'reservation_details': {'name': 'Guest Name', 'address': 'Address', 'check_in': 'Check In Date', 'check_out': 'Check Out Date'},
    'revenue_tracker': {'name': 'Guest Full Name', 'address': 'Property Address', 'check_in': 'Check-in Date', 'check_out': 'Check-out Date'},
}


def _normalize_address(addr):
    return re.sub(r'[^a-zA-Z0-9]', '', str(addr or '')).lower()


# Revenue Tracker's City column is derived from Property Address rather than
# entered by hand, so it can't drift out of sync with the address. Handles
# "Street 12, 8304 City", "Street 12 8304 City" and "Street 12, 8304 City -
# 3rd Floor (Left)" style addresses via the postal code, and falls back to
# the last comma-separated segment for the few addresses missing a postal
# code. Returns None (leave City untouched) for placeholder "addresses" that
# are actually just a room/unit description with no real city in them.
_CITY_FROM_POSTCODE_RE = re.compile(r"\b\d{4}[,\s]+([A-Za-zÀ-ÖØ-öø-ÿ][A-Za-zÀ-ÖØ-öø-ÿ.' ]*)")


def derive_city_from_address(address):
    address = str(address or '').strip()
    if not address:
        return None
    matches = list(_CITY_FROM_POSTCODE_RE.finditer(address))
    if matches:
        city = matches[-1].group(1).strip().rstrip('.').strip()
        return city or None
    parts = [p.strip() for p in address.split(',') if p.strip()]
    if len(parts) < 2:
        return None
    last = re.split(r'[\(\-–—]', parts[-1])[0].strip().rstrip('.').strip()
    if last and not re.search(r'\d', last):
        return last
    return None


def _apply_auto_city(doc):
    """Mutates `doc` in place: if it carries a Property Address, sets City
    to match. No-op when the address doesn't yield a derivable city (leaves
    whatever City value, if any, already there)."""
    if 'Property Address' not in doc:
        return
    city = derive_city_from_address(doc.get('Property Address'))
    if city:
        doc['City'] = city


def _parse_flexible_date(value):
    s = str(value or '').strip()
    if not s:
        return None
    for fmt in ('%Y-%m-%d', '%d.%m.%Y', '%d/%m/%Y', '%m/%d/%Y'):
        try:
            return datetime.datetime.strptime(s, fmt).date()
        except ValueError:
            continue
    return None


def check_name_duplicate_violation(collection_name, data, exclude_id=None, require_back_to_back=True):
    """Enforces: a guest name may appear at most twice within Reservation
    Details or Revenue Tracker, and a second entry is only allowed when
    it's a genuine back-to-back move - one booking's check-out date equals
    the other's check-in date, at a different address. Anything else (same
    address, non-contiguous dates, or a name that already appears twice)
    is rejected. Returns an error message to show the user, or None if the
    save is allowed.

    `require_back_to_back=False` (used when editing an already-saved record,
    not creating a new one) skips the date-matching check so a check-in/
    check-out date can be corrected by hand even if that momentarily breaks
    the back-to-back match - the 2-entries-per-name cap above still applies
    either way, so this can't be used to sneak in an unrelated third
    booking under the same name."""
    fields = NAME_DEDUPE_FIELDS.get(collection_name)
    if not fields:
        return None

    name = str(data.get(fields['name']) or '').strip()
    if not name:
        return None

    # Regex (not exact equality) so a stored name with stray leading/
    # trailing whitespace - common in this data - still counts as the same
    # guest instead of silently slipping past the check.
    query = {fields['name']: {'$regex': f'^\\s*{re.escape(name)}\\s*$'}}
    if exclude_id is not None:
        query['_id'] = {'$ne': exclude_id}
    try:
        existing = list(get_db()[collection_name].find(query))
    except Exception as e:
        print(f"check_name_duplicate_violation lookup failed: {e}")
        return None
    existing = [d for d in existing if str(d.get(fields['name']) or '').strip() == name]
    if not existing:
        return None

    if len(existing) >= 2:
        return f'"{name}" already has 2 entries in this sheet - a name cannot appear more than twice.'

    if not require_back_to_back:
        return None

    other = existing[0]
    new_addr = _normalize_address(data.get(fields['address']))
    other_addr = _normalize_address(other.get(fields['address']))
    new_ci = _parse_flexible_date(data.get(fields['check_in']))
    new_co = _parse_flexible_date(data.get(fields['check_out']))
    other_ci = _parse_flexible_date(other.get(fields['check_in']))
    other_co = _parse_flexible_date(other.get(fields['check_out']))

    back_to_back = (
        new_addr and other_addr and new_addr != other_addr and
        ((new_ci and other_co and new_ci == other_co) or
         (other_ci and new_co and other_ci == new_co))
    )
    if back_to_back:
        return None

    return (f'"{name}" already exists in this sheet with a different booking. '
            f'A name can only appear twice if it is a back-to-back move - '
            f'one stay\'s check-out date matching the next stay\'s check-in date, at a different address.')


def dedupe_after_save(collection_name, saved_doc_id, user=None):
    """After a create/update on Revenue Tracker or Reservation Details,
    check whether the saved record now exactly matches another one
    (ignoring serial number/audit fields) and, if so, delete the newer of
    the two so only one survives. Mongo ObjectIds encode creation time, so
    comparing them tells us which record is older."""
    if collection_name not in DUPLICATE_CHECK_EXCLUDE_FIELDS:
        return
    coll = get_db()[collection_name]
    doc = coll.find_one({'_id': saved_doc_id})
    if not doc:
        return
    dup = find_exact_duplicate(collection_name, doc, exclude_id=saved_doc_id)
    if dup:
        newer_id = max(saved_doc_id, dup['_id'])
        newer_doc = doc if newer_id == saved_doc_id else dup
        coll.delete_one({'_id': newer_id})
        log_edit(collection_name, 'delete', user, newer_id, before=newer_doc, source='sync',
                 note='Removed automatically - identical to another record')


def _next_running_number(coll, field):
    numeric = [int(str(v).strip()) for v in coll.distinct(field) if str(v).strip().isdigit()]
    return str(max(numeric) + 1) if numeric else '1'


def _create_counterpart_record(db_inst, this_collection_name, other_name, other_id_field, booking_id, doc, user=None):
    """No record exists yet on the other side for this booking ID - create
    one (instead of silently doing nothing) so the booking actually shows
    up on both sheets, with whatever common fields are already known
    copied across."""
    col_order_doc = db_inst['column_order'].find_one({'collection': other_name})
    columns = col_order_doc['columns'] if col_order_doc and col_order_doc.get('columns') else []
    new_doc = {c: '' for c in columns}
    new_doc[other_id_field] = booking_id

    for rt_field, rd_field in SIMILAR_FIELD_MAP + FILL_ONLY_FIELD_MAP:
        this_field, other_field = (rt_field, rd_field) if this_collection_name == 'revenue_tracker' else (rd_field, rt_field)
        val = doc.get(this_field)
        if not _blank(val):
            new_doc[other_field] = val

    if other_name == 'revenue_tracker':
        new_doc['SNo'] = _next_running_number(db_inst[other_name], 'SNo')
        new_doc['Currency'] = new_doc.get('Currency') or 'CHF'
        new_doc['Booking Status'] = new_doc.get('Booking Status') or 'Confirmed'
        _apply_auto_city(new_doc)
    else:
        new_doc['SL NO'] = _next_running_number(db_inst[other_name], 'SL NO')

    # Don't let the auto-sync itself create a name-duplicate violation on
    # the other sheet - if this guest name is already there in a way that
    # doesn't qualify as a back-to-back move, skip the auto-create instead
    # of inserting a record check_name_duplicate_violation would reject.
    if check_name_duplicate_violation(other_name, new_doc):
        return

    try:
        result = db_inst[other_name].insert_one(new_doc)
        mark_collection_updated(other_name)
        log_edit(other_name, 'add', user, result.inserted_id, after=new_doc, source='sync',
                 note=f'Created automatically from {_sheet_label(this_collection_name)}')
    except Exception as e:
        print(f"sync_common_fields auto-create failed: {e}")


def _normalize_name(name):
    return ' '.join(str(name or '').split()).lower()


def _find_by_guest_name(collection_name, doc_collection_name, doc):
    """Returns the single record in `collection_name` for the same guest as
    `doc` (from `doc_collection_name`), matched by guest name plus the
    check-in or check-out date. A name can appear twice (back-to-back
    move), so if that's still ambiguous the check-in date breaks the tie.
    Returns None if there's no unique match."""
    this_fields = NAME_DEDUPE_FIELDS[doc_collection_name]
    other_fields = NAME_DEDUPE_FIELDS[collection_name]
    name = _normalize_name(doc.get(this_fields['name']))
    if not name:
        return None
    first_word = name.split(' ')[0]
    try:
        candidates = list(get_db()[collection_name].find(
            {other_fields['name']: {'$regex': re.escape(first_word), '$options': 'i'}}))
    except Exception as e:
        print(f"_find_by_guest_name lookup failed: {e}")
        return None
    candidates = [c for c in candidates if _normalize_name(c.get(other_fields['name'])) == name]
    # Same name isn't enough - a guest can have a separate entry for part of
    # a longer stay (e.g. Akshay Bhandari), and linking those would copy the
    # short entry's dates over the long one. Require the check-in or the
    # check-out to match too; either one is enough, so correcting one of
    # the two dates on a sheet still syncs across.
    check_in = _parse_flexible_date(doc.get(this_fields['check_in']))
    check_out = _parse_flexible_date(doc.get(this_fields['check_out']))
    candidates = [c for c in candidates
                  if (check_in and _parse_flexible_date(c.get(other_fields['check_in'])) == check_in)
                  or (check_out and _parse_flexible_date(c.get(other_fields['check_out'])) == check_out)]
    if len(candidates) > 1:
        candidates = [c for c in candidates
                      if check_in and _parse_flexible_date(c.get(other_fields['check_in'])) == check_in]
    return candidates[0] if len(candidates) == 1 else None


def sync_common_fields(collection_name, doc, user=None):
    """After a Revenue Tracker / Reservation Details record is saved, find
    its counterpart in the other collection - by Booking Ref No <->
    Reservation ID when that picks out exactly one record, otherwise by
    guest name (plenty of rows have a blank or shared booking ID). If
    neither finds one and the booking ID or guest name is set, create a counterpart with
    the common fields copied over, so the booking actually appears on both
    sheets. If one does exist, the just-saved side pushes every shared
    field it has a value in across to the other side (so an edit on either
    sheet shows up on both, not just the first time the field was filled
    in); any field still blank on the saved side gets pulled in from the
    other side."""
    if collection_name == 'revenue_tracker':
        other_name, this_id_field, other_id_field = 'reservation_details', 'Booking Ref No', 'Reservation ID'
    elif collection_name == 'reservation_details':
        other_name, this_id_field, other_id_field = 'revenue_tracker', 'Reservation ID', 'Booking Ref No'
    else:
        return

    db_inst = get_db()
    other_coll = db_inst[other_name]
    booking_id = str(doc.get(this_id_field) or '').strip()
    matches = []
    if booking_id:
        try:
            matches = list(other_coll.find({other_id_field: {'$regex': f'^\\s*{re.escape(booking_id)}\\s*$'}}))
        except Exception as e:
            print(f"sync_common_fields lookup failed: {e}")
            return

    if len(matches) == 1:
        other_doc = matches[0]
    else:
        other_doc = _find_by_guest_name(other_name, collection_name, doc)
        if not other_doc:
            # Plenty of bookings never get a Reservation ID, so a guest name
            # is enough to create the counterpart - otherwise those guests
            # only ever show up on one sheet.
            has_name = not _blank(doc.get(NAME_DEDUPE_FIELDS[collection_name]['name']))
            if not matches and (booking_id or has_name):
                _create_counterpart_record(db_inst, collection_name, other_name, other_id_field, booking_id, doc, user)
            return

    this_updates = {}
    other_updates = {}
    for rt_field, rd_field in SIMILAR_FIELD_MAP:
        this_field, other_field = (rt_field, rd_field) if collection_name == 'revenue_tracker' else (rd_field, rt_field)
        this_val = doc.get(this_field)
        other_val = other_doc.get(other_field)
        this_blank = _blank(this_val)
        other_blank = _blank(other_val)
        if not this_blank:
            # The side that was just saved is authoritative for any field
            # it has a value in - push it across so an edit on either sheet
            # actually shows up on both, not just once when the field was
            # first blank.
            if other_val != this_val:
                other_updates[other_field] = this_val
        elif not other_blank:
            this_updates[this_field] = other_val

    for rt_field, rd_field in FILL_ONLY_FIELD_MAP:
        this_field, other_field = (rt_field, rd_field) if collection_name == 'revenue_tracker' else (rd_field, rt_field)
        this_val, other_val = doc.get(this_field), other_doc.get(other_field)
        if _blank(other_val) and not _blank(this_val):
            other_updates[other_field] = this_val
        elif _blank(this_val) and not _blank(other_val):
            this_updates[this_field] = other_val

    if collection_name == 'revenue_tracker':
        _apply_auto_city(this_updates)
    else:
        _apply_auto_city(other_updates)

    try:
        if this_updates:
            db_inst[collection_name].update_one({'_id': doc['_id']}, {'$set': this_updates})
            log_edit(collection_name, 'edit', user, doc['_id'], before=doc, after={**doc, **this_updates},
                     source='sync', note=f'Filled in from {_sheet_label(other_name)}')
        if other_updates:
            other_coll.update_one({'_id': other_doc['_id']}, {'$set': other_updates})
            mark_collection_updated(other_name)
            log_edit(other_name, 'edit', user, other_doc['_id'], before=other_doc, after={**other_doc, **other_updates},
                     source='sync', note=f'Copied from {_sheet_label(collection_name)}')
    except Exception as e:
        print(f"sync_common_fields update failed: {e}")


# ─── Property Lookup linking ───
# Bookings carry free-text addresses ("Austrasse 41, 8045 Zurich - 3F Left -S5")
# while Property Lookup has one row per unit, with floor/side encoded in the
# Property ID (AU41-3L-...). A booking is linked only when exactly one unit fits.

def _fold(text):
    text = str(text or '').lower()
    for a, b in (('ü', 'u'), ('ö', 'o'), ('ä', 'a')):
        text = text.replace(a, b)
    return re.split(r'\(?\s*moving\s+from', text)[0]


def _street_key(address):
    """'Hoflistrasse 65a (2nd floor) 8135 ...' -> 'hoflistrasse65a'."""
    text = re.sub(r'\([^)]*\)', ' ', _fold(address))
    text = re.sub(r'\bs\s*-?\s*\d\b|-\s*\d+\s+(?=\d)', ' ', text)
    m = re.match(r'[\s\-]*([a-z][a-z .\-]*?)[\s\-]*(\d+)(?:\s?([a-c])\b)?', text)
    if not m:
        return None
    return re.sub(r'[^a-z]', '', m.group(1)) + m.group(2) + (m.group(3) or '')


def _unit_hints(text):
    """Floor, side, room count and S-number mentioned in a booking's text.
    A value is None when absent, '?' when the text contradicts itself."""
    t = _fold(text)

    def only(values):
        values = set(values)
        return values.pop() if len(values) == 1 else ('?' if values else None)

    floors = [str(int(a or b)) for a, b in re.findall(r'(\d+)\s*(?:st|nd|rd|th)\s*floor|\b(\d+)\s*f\b', t)]
    floors = ['G' if f == '0' else f for f in floors]
    if re.search(r'\bg\s?f\b|ground\s*floor', t):
        floors.append('G')
    if re.search(r'basement|-\s?1\s?b\b', t):
        floors.append('B')

    sides = []
    pairs = r'(middle|right|left)[\s\-]+(middle|right|left)'
    for a, b in re.findall(pairs, t):
        sides.append(a[0].upper() + b[0].upper())
    rest = re.sub(pairs, ' ', t)
    sides += [s[0].upper() for s in re.findall(r'\b(left|right|middle)\b', rest)]
    sides += [s.upper() for s in re.findall(r'\df\s*-\s*([lmr])\b', rest)]

    rooms = [float(r) for r in re.findall(r'(?<![\d.])(\d(?:\.5)?)\s*,?\s*(?:room|zi|zimmer)', t)]
    rooms += [float(r) for r in re.findall(r'(?<![\d.])(\d\.5)(?![\d.])', t)]
    units = [int(s) for s in re.findall(r'\bs\s*-?\s*(\d)\b', t)]
    return only(floors), only(sides), only(rooms), only(units)


def match_property(address, room_text, properties):
    """The one Property Lookup row this booking belongs to, or None."""
    key = _street_key(address)
    if not key:
        return None
    candidates = [p for p in properties if _street_key(p.get('Full Address')) == key]
    floor, side, rooms, unit = _unit_hints(f'{address} | {room_text}')
    if str(room_text or '').strip().replace('.', '', 1).isdigit():
        rooms = float(str(room_text).strip())
    if '?' in (floor, side, rooms, unit):
        return None
    if not rooms and re.search(r'parking|garage', _fold(f'{address} {room_text}')):
        return None

    def code(p):
        parts = str(p.get('Property ID (FK)') or '').split('-')
        m = re.match(r'(\d+|G|B)([LMR]*)$', parts[1] if len(parts) > 1 else '')
        return m.groups() if m else (None, '')

    def fits(p):
        p_floor, p_side = code(p)
        try:
            p_rooms = float(p.get('Rooms'))
        except (TypeError, ValueError):
            p_rooms = None
        return not ((floor and p_floor and floor != p_floor)
                    or (side and p_side and side != p_side)
                    or (rooms and p_rooms and rooms != p_rooms))

    if unit:
        numbered = [p for p in candidates if _unit_hints(p.get('Full Address'))[3] == unit]
        if numbered:
            candidates = numbered
    candidates = [p for p in candidates if fits(p)]
    return candidates[0] if len(candidates) == 1 else None


def link_bookings_to_properties(user=None, dry_run=False):
    """Fill blank property fields on both booking sheets from Property
    Lookup. Never overwrites a value that is already there."""
    db_inst = get_db()
    properties = [p for p in db_inst['property_lookup'].find({}) if not _blank(p.get('Property ID (FK)'))]
    sheets = (
        ('revenue_tracker', 'Property Address', 'Rooms',
         (('Property ID (FK → Property Lookup)', 'Property ID (FK)'), ('City', 'City'),
          ('Rooms', 'Rooms'), ('SQM', 'SQM'), ('Own/Sublet', 'Own/Sublet'))),
        ('reservation_details', 'Address', 'Room Specification',
         (('Room Specification', 'Rooms'),)),
    )
    changes = []
    for name, address_field, room_field, field_map in sheets:
        for doc in list(db_inst[name].find({})):
            prop = match_property(doc.get(address_field), doc.get(room_field), properties)
            if not prop:
                continue
            updates = {}
            for field, source_field in field_map:
                value = prop.get(source_field)
                if source_field == 'Own/Sublet':
                    value = {'OWN': 'Own', 'SUB': 'Sublet'}.get(str(value).strip().upper(), value)
                if _blank(doc.get(field)) and not _blank(value):
                    updates[field] = value
            if not updates:
                continue
            changes.append((name, doc, prop, updates))
            if not dry_run:
                db_inst[name].update_one({'_id': doc['_id']}, {'$set': updates})
                log_edit(name, 'edit', user, doc['_id'], before=doc, after={**doc, **updates},
                         source='sync', note='Filled in from Property Lookup')
    if not dry_run:
        for name in {c[0] for c in changes}:
            mark_collection_updated(name)
    return changes


def datetime_to_iso_z(dt):
    if not dt:
        return None
    return dt.replace(microsecond=0).isoformat() + 'Z'

@app.route('/login')
def login():
    return send_from_directory('.', 'login.html')

@app.route('/')
def index():
    # Serves the HTML frontend
    return send_from_directory('.', 'index.html')

@app.route('/mortgage-dashboard')
def mortgage_dashboard():
    # Serves the mortgage register dashboard
    return send_from_directory('.', 'mortgage_dashboard.html')

@app.route('/upload', methods=['POST'])
def handle_upload():
    """Handles parsing and uploading the Excel file to the database"""
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "No file uploaded."}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"success": False, "message": "No file selected."}), 400
        
    try:
        filename = file.filename.lower()
        if filename.endswith('.csv'):
            df = pd.read_csv(file.stream)
            df = df.dropna(how='all')
            collection_name = file.filename.rsplit('.', 1)[0]
            records = df.to_dict('records')
            if records:
                get_db()[collection_name].insert_many(records)
                mark_collection_updated(collection_name)
                return jsonify({"success": True, "message": f"Success! {len(records)} rows -> '{collection_name}'"})
            return jsonify({"success": True, "message": "CSV file was empty."})
            
        # If it's an Excel file
        xls = pd.ExcelFile(file.stream, engine='openpyxl')
        # Standardize column names to be MongoDB safe (remove dots, trim spaces)
        def clean_headers(df):
            new_cols = {}
            for col in df.columns:
                clean_col = str(col).replace('.', '').strip()
                new_cols[col] = clean_col
            return df.rename(columns=new_cols)

        # Replace NaN with None (null) for MongoDB compatibility
        def clean_data(df):
            return df.where(pd.notnull(df), None)

        sheets_inserted = {}
        for sheet in xls.sheet_names:
            df = pd.read_excel(xls, sheet_name=sheet)
            df = df.dropna(how='all')
            if not df.empty:
                df = clean_headers(df)
                df = clean_data(df)
                records = [r for r in df.to_dict('records') if any(val for key, val in r.items() if val and str(val).strip())]
                if records:
                    get_db()[sheet].insert_many(records)
                    mark_collection_updated(sheet)

                sheets_inserted[sheet] = len(records)
                
        msg = ", ".join([f"{count} rows -> '{sheet}'" for sheet, count in sheets_inserted.items()])
        if not sheets_inserted:
            msg = "Empty file, nothing imported."
            
        return jsonify({"success": True, "message": f"Success! {msg}"})
    except Exception as e:
        return jsonify({"success": False, "message": f"Database Error: {str(e)}"}), 500

@app.route('/upload_occupancy', methods=['POST'])
def handle_upload_occupancy():
    """Handles the specific 'TOTAL APARTMENTS' occupancy Excel format and maps it to the new hierarchy."""
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "No file uploaded."}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"success": False, "message": "No file selected."}), 400
        
    try:
        xls = pd.ExcelFile(file.stream, engine='openpyxl')

        # Property_Details_V4 files use "PROPERTY MASTER" with headers in row 1 (header=0),
        # while legacy occupancy files often use "Sheet 1" with headers in row 2 (header=1).
        if 'PROPERTY MASTER' in xls.sheet_names:
            sheet_name = 'PROPERTY MASTER'
            header_row = 0
        elif 'OCCUPANCY -Apartment' in xls.sheet_names:
            sheet_name = 'OCCUPANCY -Apartment'
            header_row = 1
        elif 'Sheet 1' in xls.sheet_names:
            sheet_name = 'Sheet 1'
            header_row = 1
        else:
            sheet_name = xls.sheet_names[0]
            header_row = 0

        df = pd.read_excel(xls, sheet_name=sheet_name, header=header_row)

        # Clean headers specifically for MongoDB compatibility and UI key matching.
        # This removes dots, tabs, and repeated spaces (e.g., "NO. OF ROOMS", "Location\t-").
        df.columns = [
            re.sub(r'\s+', ' ', str(c).replace('.', '').replace('\t', ' ')).strip()
            for c in df.columns
        ]
        
        # Filter out empty rows
        df = df.dropna(how='all')
        # Replace NaN with None
        df = df.where(pd.notnull(df), None)
        
        records = [r for r in df.to_dict('records') if any(val for key, val in r.items() if val and str(val).strip())]
        if records:

            # Clear old data before "populating" with new data
            get_db()['property details data'].delete_many({})
            get_db()['property details data'].insert_many(records)
            mark_collection_updated('property details data')
            
        return jsonify({
            "success": True, 
            "message": f"Success! Uploaded {len(records)} records from '{sheet_name}' into 'property details data'."
        })
    except Exception as e:
        return jsonify({"success": False, "message": f"ETL Error: {str(e)}"}), 500

@app.route('/upload_verwaltung', methods=['POST'])
def handle_upload_verwaltung():
    """Specifically handles the Verwaltung Contacts Excel file with multi-sheet parsing."""
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "No file uploaded."}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"success": False, "message": "No file selected."}), 400
        
    try:
        xls = pd.ExcelFile(file.stream, engine='openpyxl')
        db_inst = get_db()
        
        def clean_val(v):
            if v is None: return None
            if isinstance(v, float) and math.isnan(v): return None
            return str(v).strip()

        # 1. VERWALTUNG CONTACTS sheet
        if "VERWALTUNG CONTACTS" in xls.sheet_names:
            raw = pd.read_excel(xls, sheet_name="VERWALTUNG CONTACTS", header=None)
            col_names = raw.iloc[1].tolist()
            clean_cols = [str(c).replace("\u2192", "->").replace("→", "->").strip() for c in col_names]
            
            df = raw.iloc[2:].copy()
            df.columns = clean_cols
            df = df.dropna(how="all")
            
            rename_map = {
                "Property ID": "PROPERTY_ID",
                "Property Address": "PROPERTY_ADDRESS",
                "OWN / SUB": "OWN_SUB",
                "Agency / Verwaltung Name": "AGENCY_NAME",
                "Agency Address": "AGENCY_ADDRESS",
                "Contact 1 -> Name": "CONTACT1_NAME",
                "Contact 1 -> Mobile": "CONTACT1_MOBILE",
                "Contact 1 -> Landline": "CONTACT1_LANDLINE",
                "Contact 1 -> Email": "CONTACT1_EMAIL",
                "Contact 2 -> Name": "CONTACT2_NAME",
                "Contact 2 -> Mobile": "CONTACT2_MOBILE",
                "Contact 2 -> Landline": "CONTACT2_LANDLINE",
                "Contact 2 -> Email": "CONTACT2_EMAIL",
                "Hauswart -> Name": "HAUSWART_NAME",
                "Hauswart -> Mobile": "HAUSWART_MOBILE",
                "Hauswart -> Landline / Tel": "HAUSWART_LANDLINE",
                "Hauswart -> Email": "HAUSWART_EMAIL",
                "Remarks": "REMARKS",
            }

            
            new_col_map = {}
            for old_col in df.columns:
                matched = False
                for pattern, new_name in rename_map.items():
                    # Robust matching
                    p_norm = "".join(c.lower() for c in pattern if c.isalnum())
                    o_norm = "".join(c.lower() for c in old_col if c.isalnum())
                    if p_norm in o_norm:
                        new_col_map[old_col] = new_name
                        matched = True
                        break

                if not matched: new_col_map[old_col] = old_col

            df = df.rename(columns=new_col_map)
            records = []
            for _, row in df.iterrows():
                rec = {k: clean_val(v) for k, v in row.items()}
                # Skip rows that are effectively empty (no meaningful data)
                if any(val for key, val in rec.items() if val and str(val).strip()):
                    records.append(rec)

            
            if records:
                db_inst["verwaltung_contacts"].delete_many({})
                db_inst["verwaltung_contacts"].insert_many(records)
                mark_collection_updated('verwaltung_contacts')

        # 2. AGENCY SUMMARY sheet
        if "AGENCY SUMMARY" in xls.sheet_names:
            raw2 = pd.read_excel(xls, sheet_name="AGENCY SUMMARY", header=None)
            agency_cols = raw2.iloc[1].tolist()
            df2 = raw2.iloc[2:].copy()
            df2.columns = [str(c).strip() for c in agency_cols]
            df2 = df2.dropna(how="all")
            
            agency_rename = { "#": "RANK", "AGENCY / VERWALTUNG": "AGENCY_NAME", "PROPERTY COUNT": "PROPERTY_COUNT", "PROPERTY IDs": "PROPERTY_IDS" }
            df2 = df2.rename(columns={c: agency_rename.get(c, c) for c in df2.columns})
            
            agency_records = []
            for _, row in df2.iterrows():
                rec = {k: clean_val(v) for k, v in row.items()}
                if rec.get("AGENCY_NAME"): agency_records.append(rec)
                
            if agency_records:
                db_inst["agency_summary"].delete_many({})
                db_inst["agency_summary"].insert_many(agency_records)
                mark_collection_updated('agency_summary')

        return jsonify({"success": True, "message": "Successfully updated Verwaltung Contacts and Agency Summary collections."})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({"success": False, "message": f"Verwaltung Upload Error: {str(e)}"}), 500

@app.route('/upload_guest_client', methods=['POST'])
def handle_upload_guest_client():
    """Handles the SINHAS_Guest_Client_Database Excel file with specific header row indexing."""
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "No file uploaded."}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"success": False, "message": "No file selected."}), 400
        
    try:
        xls = pd.ExcelFile(file.stream, engine='openpyxl')
        db_inst = get_db()
        
        def clean_val(v):
            if v is None: return None
            if isinstance(v, float) and math.isnan(v): return None
            return str(v).strip()

        sheets_info = [
            # (sheet_name, collection_name, header_row_idx, include_skeleton_rows)
            # include_skeleton_rows=True  -> insert ALL rows, even if only S.No. is populated
            ("Guest Profiles", "guest_profiles", 3, True),
            ("Property Lookup", "property_lookup", 2, False),
            ("Revenue Tracker", "revenue_tracker", 3, False)
        ]
        
        messages = []
        for sheet_name, col_name, header_idx, include_skeleton in sheets_info:
            if sheet_name in xls.sheet_names:
                df = pd.read_excel(xls, sheet_name=sheet_name, header=header_idx)
                
                # Store original column order BEFORE cleaning headers
                original_columns = list(df.columns)
                
                # Clean headers
                df.columns = [str(c).replace("\n", " ").replace(".", "").strip() for c in df.columns]
                
                # Store the cleaned column order for reference
                cleaned_columns = list(df.columns)
                
                df = df.dropna(how="all")
                
                records = []
                for _, row in df.iterrows():
                    rec = {k: clean_val(v) for k, v in row.items()}
                    
                    if include_skeleton:
                        # For Guest Profiles: include ALL rows that have at least an S.No.
                        # This ensures the full schema table (even empty rows) is visible and editable
                        sno_val = rec.get('SNo') or rec.get('S No') or rec.get('SNO')
                        if sno_val and str(sno_val).strip():
                            records.append(rec)
                    else:
                        # For other sheets: only include rows with meaningful data beyond S.No.
                        if any(val for key, val in rec.items() if val and str(val).strip() and str(key).lower() not in ('sno', 's no', 's.no.')):
                            records.append(rec)
                        
                if records:
                    db_inst[col_name].delete_many({})
                    db_inst[col_name].insert_many(records)
                    mark_collection_updated(col_name)
                    
                    # Store column order metadata
                    db_inst['column_order'].delete_one({'collection': col_name})
                    db_inst['column_order'].insert_one({
                        'collection': col_name,
                        'columns': cleaned_columns,
                        'timestamp': datetime.datetime.now()
                    })
                    
                    messages.append(f"{len(records)} rows -> '{sheet_name}'")
                    
        if not messages:
            return jsonify({"success": True, "message": "No relevant data found in sheets."})
            
        return jsonify({"success": True, "message": "Success! " + ", ".join(messages)})
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({"success": False, "message": f"Guest Client Upload Error: {str(e)}"}), 500


@app.route('/add_city', methods=['POST'])
def add_city():
    """Manual endpoint example for adding a single city to the cities table"""
    data = request.json
    try:
        get_db().cities.insert_one(data)
        return jsonify({"success": True, "message": f"Successfully added city: {data.get('city_name')}"})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/add_property', methods=['POST'])
def add_property():
    """Manually insert a single record into the 'property details data' collection"""
    data = request.json
    try:
        get_db()['property details data'].insert_one(data)
        mark_collection_updated('property details data')
        addr = data.get('Apartment address', 'record')
        city = data.get('City', '')
        return jsonify({"success": True, "message": f"Successfully added property '{addr}' in {city}."})
    except Exception as e:
        return jsonify({"success": False, "message": str(e)}), 500

@app.route('/download_csv', methods=['GET'])
def download_csv():
    collection_name = request.args.get('collection', 'property details data')
    try:
        cursor = get_db()[collection_name].find({})
        docs = list(cursor)
        if not docs:
            return "No data found for collection.", 404
            
        output = io.StringIO()
        writer = csv.writer(output)
        
        # Get all unique headers across docs to be safe
        keys_set = set()
        for doc in docs:
            keys_set.update(doc.keys())
        keys = list(keys_set)
        if '_id' in keys: keys.remove('_id')
        
        # Write headers
        writer.writerow(keys)
        
        # Write rows
        for doc in docs:
            writer.writerow([str(doc.get(k, '')) for k in keys])
            
        output.seek(0)
        return Response(
            output.getvalue(),
            mimetype="text/csv",
            headers={"Content-Disposition": f"attachment;filename={collection_name}_export.csv"}
        )
    except Exception as e:
        return f"Error exporting CSV: {str(e)}", 500


# Columns that get an in-cell dropdown (Excel data validation) on export,
# keyed by collection name, so editing common enum-like fields in the
# exported spreadsheet stays consistent instead of free-text typos.
DROPDOWN_COLUMNS = {
    'revenue_tracker': {
        'Own/Sublet': ['Own', 'Sublet'],
        'Payment Status': ['Paid', 'Unpaid', 'OTA', 'No Deposit', 'Hold(untill other vacate)', "Move into SINHA'S"],
        'Payment Method': ['Cash', 'Bank Transfer'],
    }
}


def _build_styled_excel_response(df, collection_name, filename_suffix='export'):
    """Writes df to a styled .xlsx (borders, bold header, sized columns,
    dropdown validation for known enum columns) and returns it as a Flask
    download response. Shared by the full-collection and filtered exports
    so both spreadsheets look identical."""
    output = io.BytesIO()
    with pd.ExcelWriter(output, engine='openpyxl') as writer:
        df.to_excel(writer, index=False, sheet_name='Data Export')

        ws = writer.sheets['Data Export']
        n_rows = len(df) + 1  # +1 for header row
        n_cols = len(df.columns)

        # Thin border on every cell so each column reads as visually separated
        thin_side = Side(style='thin', color='B0B0B0')
        border = Border(left=thin_side, right=thin_side, top=thin_side, bottom=thin_side)
        for row in ws.iter_rows(min_row=1, max_row=n_rows, min_col=1, max_col=n_cols):
            for cell in row:
                cell.border = border

        header_font = Font(bold=True)
        for cell in ws[1]:
            cell.font = header_font

        for i, col_name in enumerate(df.columns, start=1):
            letter = get_column_letter(i)
            max_len = max([len(str(col_name))] + [len(str(v)) for v in df[col_name].astype(str).head(200)])
            ws.column_dimensions[letter].width = min(max(max_len + 2, 10), 45)

        # Dropdown data validation for known enum-like columns
        dropdowns = DROPDOWN_COLUMNS.get(collection_name, {})
        for col_name, options in dropdowns.items():
            if col_name not in df.columns:
                continue
            col_idx = list(df.columns).index(col_name) + 1
            letter = get_column_letter(col_idx)
            dv = DataValidation(
                type='list',
                formula1=f'"{",".join(options)}"',
                allow_blank=True,
                showDropDown=False
            )
            ws.add_data_validation(dv)
            dv.add(f'{letter}2:{letter}{n_rows}')

    output.seek(0)
    return Response(
        output.getvalue(),
        mimetype="application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        headers={"Content-Disposition": f"attachment;filename={collection_name.replace(' ', '_')}_{filename_suffix}.xlsx"}
    )


@app.route('/api/export-excel', methods=['GET'])
def export_excel():
    """Exports the entire property details collection to a real Excel (.xlsx) file."""
    collection_name = request.args.get('collection', 'property details data')
    try:
        cursor = get_db()[collection_name].find({})
        docs = list(cursor)
        if not docs:
            return "No data found for collection.", 404

        # Convert to DataFrame
        df = pd.DataFrame(docs)
        if '_id' in df.columns:
            df.drop(columns=['_id'], inplace=True)

        # Respect the saved column order for this collection, if any
        col_order_doc = get_db()['column_order'].find_one({'collection': collection_name})
        if col_order_doc and col_order_doc.get('columns'):
            ordered = [c for c in col_order_doc['columns'] if c in df.columns]
            ordered += [c for c in df.columns if c not in ordered]
            df = df[ordered]

        return _build_styled_excel_response(df, collection_name, 'export')
    except Exception as e:
        return f"Error exporting Excel: {str(e)}", 500


@app.route('/api/export-excel-filtered', methods=['POST'])
def export_excel_filtered():
    """Exports a client-supplied set of rows (already filtered/ordered by
    the dashboard's own column filters + overall Year/Month filter) so the
    downloaded spreadsheet always matches what's currently on screen,
    instead of re-querying the full collection from MongoDB."""
    try:
        payload = request.json or {}
        collection_name = payload.get('collection', 'data')
        columns = payload.get('columns') or []
        rows = payload.get('rows') or []
        if not rows:
            return "No data to export.", 404

        df = pd.DataFrame(rows)
        if '_id' in df.columns:
            df.drop(columns=['_id'], inplace=True)
        if columns:
            ordered = [c for c in columns if c in df.columns]
            ordered += [c for c in df.columns if c not in ordered]
            df = df[ordered]

        return _build_styled_excel_response(df, collection_name, 'filtered_export')
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/admin')
def admin():
    # Serves the Admin HTML frontend
    return send_from_directory('.', 'admin.html')

@app.route('/api/data/<path:collection>', methods=['GET'])
def get_data(collection):
    collection = unquote(collection)  # Fix Vercel not decoding %20 in path params
    try:
        page = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', 10))
        search = request.args.get('search', '').strip()
        f_col = request.args.get('f_col', '').strip()
        f_val = request.args.get('f_val', '').strip()
        sort_field = request.args.get('sort', '_id')
        sort_order = int(request.args.get('order', -1)) # Default to descending (newest)
        skip = (page - 1) * limit

        query = {}

        # 1. Broad Search Clause (Across all string/int fields)
        if search:
            regex = re.compile(search, re.IGNORECASE)
            sample = get_db()[collection].find_one()
            if sample:
                or_clauses = []
                for key, val in sample.items():
                    if key != '_id':
                        if isinstance(val, str):
                            or_clauses.append({key: {"$regex": regex}})
                        elif isinstance(val, (int, float)) and search.replace('.', '', 1).isdigit():
                            try:
                                if '.' in search: or_clauses.append({key: float(search)})
                                else: or_clauses.append({key: int(search)})
                            except: pass
                if or_clauses:
                    query = {'$or': or_clauses}

        # 2. Precision Column Filter (Overrides or ANDs with search)
        if f_col and f_val:
            # Use case-insensitive regex for robustness against Title/Upper case labels
            filter_clause = {f_col: {"$regex": f"^{f_val}$", "$options": "i"}}
            if query:
                # If we have a general search, we AND it with the column filter
                query = {"$and": [query, filter_clause]}
            else:
                query = filter_clause

        db_inst = get_db()
        cursor = db_inst[collection].find(query).sort(sort_field, sort_order)
        total = db_inst[collection].count_documents(query)

        docs = list(cursor.skip(skip).limit(limit))
        for doc in docs:
            doc['_id'] = str(doc['_id'])
            for k, v in doc.items():
                if isinstance(v, ObjectId):
                    doc[k] = str(v)
                elif isinstance(v, float) and math.isnan(v):
                    doc[k] = None

        return jsonify({
            'data': docs,
            'total': total,
            'page': page,
            'limit': limit,
            'totalPages': math.ceil(total / limit) if limit > 0 else 1,
            '_col': collection,          # debug: what Flask received
            '_col_repr': repr(collection)  # debug: show exact bytes
        })
    except Exception as e:
        return jsonify({'data': [], 'total': 0, 'page': 1, 'limit': 10, 'totalPages': 0, 'error': str(e), '_col': collection}), 200

@app.route('/api/debug', methods=['GET'])
def debug_connection():
    """Debug endpoint to check MongoDB connectivity and collection state on Vercel"""
    try:
        db_inst = get_db()
        collections = db_inst.list_collection_names()
        counts = {}
        for col in collections:
            try:
                counts[col] = db_inst[col].count_documents({})
            except Exception as ce:
                counts[col] = f"ERROR: {ce}"
        return jsonify({
            'success': True,
            'mongo_uri_set': bool(os.getenv('MONGO_URI')),
            'collections': collections,
            'counts': counts
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e), 'mongo_uri_set': bool(os.getenv('MONGO_URI'))}), 500


@app.route('/api/update/<path:collection>/<doc_id>', methods=['POST'])
def update_data(collection, doc_id):
    collection = unquote(collection)  # Fix Vercel URL encoding
    try:
        data = request.json
        if '_id' in data:
            del data['_id']
            
        # Use fetch-merge-replace to allow field names with dots/special characters
        existing = get_db()[collection].find_one({'_id': ObjectId(doc_id)})
        if not existing:
            return jsonify({'success': False, 'message': 'Record not found.'}), 404
            
        existing.update(data)
        # Ensure _id is handled correctly (pymongo insert/replace will error if _id is in the doc and different, 
        # but here it's the same so it's fine, or we can ensure it's removed if needed)
        # but ObjectId is fine.
        result = get_db()[collection].replace_one({'_id': ObjectId(doc_id)}, existing)
        
        if result.modified_count > 0:
            mark_collection_updated(collection)
            return jsonify({'success': True, 'message': 'Record updated successfully.'})
        return jsonify({'success': True, 'message': 'No changes were made.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/delete/<path:collection>/<doc_id>', methods=['DELETE'])
def delete_data(collection, doc_id):
    collection = unquote(collection)
    if collection != 'property details data':
        return jsonify({'success': False, 'message': 'Delete not allowed for this collection.'}), 403
    try:
        result = get_db()[collection].delete_one({'_id': ObjectId(doc_id)})
        if result.deleted_count == 0:
            return jsonify({'success': False, 'message': 'Record not found.'}), 404
        mark_collection_updated(collection)
        return jsonify({'success': True, 'message': 'Record deleted successfully.'})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400

@app.route('/api/create/<path:collection>', methods=['POST'])
def create_data(collection):
    collection = unquote(collection)  # Fix Vercel URL encoding
    try:
        data = request.json
        if '_id' in data:
            del data['_id']

        # Don't create a record that's identical (in every real field) to
        # one that already exists - point back at the existing one instead.
        if collection in DUPLICATE_CHECK_EXCLUDE_FIELDS:
            existing = find_exact_duplicate(collection, data)
            if existing:
                return jsonify({
                    'success': True,
                    'message': 'An identical record already exists - not creating a duplicate.',
                    'id': str(existing['_id']),
                    'duplicate': True
                })

        name_violation = check_name_duplicate_violation(collection, data)
        if name_violation:
            return jsonify({'success': False, 'message': name_violation}), 400

        result = get_db()[collection].insert_one(data)

        if result.inserted_id:
            mark_collection_updated(collection)
            if collection in ('revenue_tracker', 'reservation_details'):
                data['_id'] = result.inserted_id
                user = _request_user(data)
                log_edit(collection, 'add', user, result.inserted_id, after=data)
                sync_common_fields(collection, data, user)
            link_bookings_to_properties(user)
            return jsonify({'success': True, 'message': 'Record created successfully.', 'id': str(result.inserted_id)})
        return jsonify({'success': False, 'message': 'Failed to create record.'}), 400
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 400


@app.route('/api/edit-log', methods=['GET'])
def get_edit_log():
    """Edit log entries between `start` and `end` (ISO timestamps, UTC -
    the dashboard converts the picked local day into this range), newest
    first. Optional `collection` / `user` filters."""
    try:
        def parse_iso(s):
            s = (s or '').strip().replace('Z', '+00:00')
            dt = datetime.datetime.fromisoformat(s)
            if dt.tzinfo is not None:
                dt = dt.astimezone(datetime.timezone.utc).replace(tzinfo=None)
            return dt

        try:
            start = parse_iso(request.args.get('start'))
            end = parse_iso(request.args.get('end'))
        except ValueError:
            return jsonify({'success': False, 'message': 'start and end must be ISO timestamps'}), 400

        query = {'at': {'$gte': start, '$lt': end}}
        collection = request.args.get('collection', '').strip()
        if collection:
            query['collection'] = collection
        user = request.args.get('user', '').strip()
        if user:
            query['user'] = user

        docs = list(get_db()[EDIT_LOG_COLLECTION].find(query).sort('at', -1).limit(5000))
        for d in docs:
            d['_id'] = str(d['_id'])
            d['at'] = datetime_to_iso_z(d['at'])
        return jsonify({'success': True, 'entries': docs})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500


@app.route('/api/collection-last-updated', methods=['GET'])
def collection_last_updated():
    collection = request.args.get('collection', 'property details data').strip()
    if not collection:
        return jsonify({'success': False, 'message': 'collection is required'}), 400

    try:
        doc = get_db()[SYNC_META_COLLECTION].find_one({'collection': collection})
        updated_at = doc.get('updated_at') if doc else None
        return jsonify({
            'success': True,
            'collection': collection,
            'lastUpdated': datetime_to_iso_z(updated_at)
        })
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/stats', methods=['GET'])
def get_stats():
    try:
        import math
        def safe_str(v):
            """Convert value to string safely, treating NaN/None as empty."""
            if v is None:
                return None
            try:
                if isinstance(v, float) and math.isnan(v):
                    return None
            except Exception:
                pass
            return str(v)

        # Core collection
        sinhas_col = get_db()['property details data']
        
        # ─── DASHBOARD STATS ───
        # Filter: Exclude "SURRENDERED" from total counts and graphs
        status_field = 'OCCUPIED/VACANT/PARTIALLY OCCUPIED/MAINTENANCE'
        filter_query = {status_field: {"$ne": "SURRENDERED"}}

        sinhas_total = sinhas_col.count_documents(filter_query)
        sinhas_occupied = sinhas_col.count_documents({status_field: "OCCUPIED"})
        sinhas_available = sinhas_col.count_documents({status_field: "VACANT"})
        sinhas_partially = sinhas_col.count_documents({status_field: "PARTIALLY OCCUPIED"})
        sinhas_maintenance = sinhas_col.count_documents({status_field: "MAINTENANCE"})

        # Group by Property Type
        type_field = 'PROPERTY TYPE-APARTMENT/HOUSE/CHALET/OFFICE/PARKING/GARAGE'
        pipeline_types = [
            {"$match": filter_query},
            {"$group": {"_id": f"${type_field}", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        types_data = list(sinhas_col.aggregate(pipeline_types))

        # City Distribution
        pipeline_cities = [
            {"$match": {"CITY": {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": "$CITY", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        cities_data = list(sinhas_col.aggregate(pipeline_cities))

        # Class Distribution
        class_field = 'PROPERTY CLASS (A/B/C)'
        pipeline_class = [
            {"$match": filter_query},
            {"$group": {"_id": f"${class_field}", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}}
        ]
        class_data = list(sinhas_col.aggregate(pipeline_class))

        # OTA Distribution
        ota_field = 'OTA/NON OTA'
        pipeline_ota = [
            {"$match": {ota_field: {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": f"${ota_field}", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        ota_data = list(sinhas_col.aggregate(pipeline_ota))

        # Canton Distribution
        pipeline_cantons = [
            {"$match": {"CANTON": {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": "$CANTON", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        cantons_data = list(sinhas_col.aggregate(pipeline_cantons))

        # ─── PHYSICAL ATTRIBUTES STATS ───
        pa_col = get_db()['physical_attributes']
        pa_records = pa_col.count_documents({})
        pa_total = pa_records

        # Count filled vs unfilled records (has BLDG_YEAR_BUILT populated as an indicator)
        pa_filled = pa_col.count_documents({'BLDG_YEAR_BUILT': {"$ne": None}})
        pa_empty  = pa_records - pa_filled

        # Lift availability
        pa_lift_yes = pa_col.count_documents({'LIFT_PRESENT': {"$nin": [None]}})
        pa_lift_no  = pa_records - pa_lift_yes

        # Parking availability
        pa_parking_yes = pa_col.count_documents({'PARKING_AVAILABLE': {"$nin": [None]}})
        pa_parking_no  = pa_records - pa_parking_yes

        # Address coverage (has address)
        pa_has_address = pa_col.count_documents({'ADDRESS': {"$ne": None}})

        # ─── FURNISHINGS & INVENTORY STATS ───
        fi_col = get_db()['furnishings_inventory']
        fi_records = fi_col.count_documents({})
        fi_total = fi_records

        # Check if basic info like bed count is populated
        fi_filled = fi_col.count_documents({'BED_TOTAL_COUNT': {"$ne": None}})
        fi_empty = fi_records - fi_filled

        # TV presence
        fi_tv_yes = fi_col.count_documents({'TV_COUNT': {"$gt": 0}})
        fi_tv_no = fi_records - fi_tv_yes

        # Address coverage
        fi_has_address = fi_col.count_documents({'ADDRESS': {"$ne": None}})

        # Category breakdown by address city (extract city from "Street, Zip City" format)
        pipeline_pa_cities = [
            {"$match": {"ADDRESS": {"$type": "string"}}},
            {"$project": {"city_raw": {"$trim": {"input": {"$arrayElemAt": [{"$split": ["$ADDRESS", ","]}, -1]}}}}},
            {"$project": {"city": {"$trim": {"input": {"$arrayElemAt": [{"$split": ["$city_raw", " "]}, -1]}}}}},
            {"$group": {"_id": "$city", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        pa_cities_data = list(pa_col.aggregate(pipeline_pa_cities))

        pipeline_fi_cities = [
            {"$match": {"ADDRESS": {"$type": "string"}}},
            {"$project": {"city_raw": {"$trim": {"input": {"$arrayElemAt": [{"$split": ["$ADDRESS", ","]}, -1]}}}}},
            {"$project": {"city": {"$trim": {"input": {"$arrayElemAt": [{"$split": ["$city_raw", " "]}, -1]}}}}},
            {"$group": {"_id": "$city", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        fi_cities_data = list(fi_col.aggregate(pipeline_fi_cities))

        vc_col = get_db()['verwaltung_contacts']
        vc_total = vc_col.count_documents({})
        
        vc_has_contact1 = vc_col.count_documents({'CONTACT1_NAME': {"$ne": None}})
        vc_has_hauswart = vc_col.count_documents({'HAUSWART_NAME': {"$ne": None}})
        
        # Additional deep-dive stats for "all details"
        vc_total_mobiles = vc_col.count_documents({
            "$or": [
                {'CONTACT1_MOBILE': {"$ne": None}},
                {'CONTACT2_MOBILE': {"$ne": None}},
                {'HAUSWART_MOBILE': {"$ne": None}}
            ]
        })
        vc_total_emails = vc_col.count_documents({
            "$or": [
                {'CONTACT1_EMAIL': {"$ne": None}},
                {'CONTACT2_EMAIL': {"$ne": None}},
                {'HAUSWART_EMAIL': {"$ne": None}}
            ]
        })
        vc_total_landlines = vc_col.count_documents({
            "$or": [
                {'CONTACT1_LANDLINE': {"$ne": None}},
                {'CONTACT2_LANDLINE': {"$ne": None}},
                {'HAUSWART_LANDLINE': {"$ne": None}}
            ]
        })
        
        as_col = get_db()['agency_summary']
        as_data = list(as_col.find({"AGENCY_NAME": {"$ne": None}}).sort("PROPERTY_COUNT", -1).limit(10))

        # ─── GUEST PROFILES STATS ───
        gp_col = get_db()['guest_profiles']
        gp_total = gp_col.count_documents({})
        
        # Nationality Distribution
        pipeline_nationality = [
            {"$match": {"Nationality / Citizenship": {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": "$Nationality / Citizenship", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        nationality_data = list(gp_col.aggregate(pipeline_nationality))

        # ─── PROPERTY LOOKUP STATS ───
        pl_col = get_db()['property_lookup']
        pl_total = pl_col.count_documents({})

        pipeline_own_sublet = [
            {"$match": {"Own/Sublet": {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": "$Own/Sublet", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        own_sublet_data = list(pl_col.aggregate(pipeline_own_sublet))

        # ─── REVENUE TRACKER STATS ───
        rt_col = get_db()['revenue_tracker']
        rt_total = rt_col.count_documents({})
        
        pipeline_stay_type = [
            {"$match": {"Stay Type (Short/Long)": {"$exists": True, "$type": "string"}}},
            {"$group": {"_id": "$Stay Type (Short/Long)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        stay_type_data = list(rt_col.aggregate(pipeline_stay_type))

        return jsonify({
            "success": True,
            "stats": {
                "total": sinhas_total,
                "occupied": sinhas_occupied,
                "available": sinhas_available,
                "partially": sinhas_partially,
                "maintenance": sinhas_maintenance,
                "pa_total": pa_total,
                "pa_records": pa_records,
                "fi_total": fi_total,
                "fi_records": fi_records,
                "vc_total": vc_total,
                "vc_total_mobiles": vc_total_mobiles,
                "vc_total_emails": vc_total_emails,
                "vc_total_landlines": vc_total_landlines,
                "vc_has_contact1": vc_has_contact1,
                "vc_has_hauswart": vc_has_hauswart,
                "gp_total": gp_total,
                "pl_total": pl_total,
                "rt_total": rt_total
            },
            "charts": {
                "occupancy": [
                    {"label": "Occupied", "value": sinhas_occupied},
                    {"label": "Vacant", "value": sinhas_available},
                    {"label": "Partially Occupied", "value": sinhas_partially},
                    {"label": "Maintenance", "value": sinhas_maintenance}
                ],
                "types": [{"label": safe_str(t['_id']), "value": t['count']} for t in types_data if safe_str(t['_id'])],
                "cities": [{"label": safe_str(c['_id']), "value": c['count']} for c in cities_data if safe_str(c['_id'])],
                "classes": [{"label": safe_str(cl['_id']), "value": cl['count']} for cl in class_data if safe_str(cl['_id'])],
                "otas": [{"label": safe_str(o['_id']), "value": o['count']} for o in ota_data if safe_str(o['_id'])],
                "cantons": [{"label": safe_str(cn['_id']), "value": cn['count']} for cn in cantons_data if safe_str(cn['_id'])],
                "pa_fill_rate": [
                    {"label": "Attributes Filled", "value": pa_filled},
                    {"label": "Pending Entry", "value": pa_empty}
                ],
                "pa_address_coverage": [
                    {"label": "Has Address", "value": pa_has_address},
                    {"label": "Missing Address", "value": pa_records - pa_has_address}
                ],
                "pa_cities": [{"label": safe_str(pc['_id']), "value": pc['count']} for pc in pa_cities_data if safe_str(pc['_id'])],
                "fi_fill_rate": [
                    {"label": "Attributes Filled", "value": fi_filled},
                    {"label": "Pending Entry", "value": fi_empty}
                ],
                "fi_address_coverage": [
                    {"label": "Has Address", "value": fi_has_address},
                    {"label": "Missing Address", "value": fi_records - fi_has_address}
                ],
                "fi_tv_presence": [
                    {"label": "Has TV", "value": fi_tv_yes},
                    {"label": "No TV", "value": fi_tv_no}
                ],
                "fi_cities": [{"label": safe_str(fc['_id']), "value": fc['count']} for fc in fi_cities_data if safe_str(fc['_id'])],
                "vc_contact1_coverage": [
                    {"label": "Has Contact 1", "value": vc_has_contact1},
                    {"label": "Missing Contact 1", "value": vc_total - vc_has_contact1}
                ],
                "vc_hauswart_coverage": [
                    {"label": "Has Hauswart", "value": vc_has_hauswart},
                    {"label": "Missing Hauswart", "value": vc_total - vc_has_hauswart}
                ],
                "vc_agencies": [{"label": safe_str(a['AGENCY_NAME']), "value": a['PROPERTY_COUNT']} for a in as_data if safe_str(a['AGENCY_NAME'])],
                "gp_nationalities": [{"label": safe_str(n['_id']), "value": n['count']} for n in nationality_data if safe_str(n['_id'])],
                "pl_own_sublet": [{"label": safe_str(o['_id']), "value": o['count']} for o in own_sublet_data if safe_str(o['_id'])],
                "rt_stay_types": [{"label": safe_str(s['_id']), "value": s['count']} for s in stay_type_data if safe_str(s['_id'])]
            }
        })
    except Exception as e:
        import traceback
        return jsonify({'success': False, 'message': str(e), 'trace': traceback.format_exc()}), 500

@app.route('/api/collections', methods=['GET'])
def get_collections():
    try:
        # Get all collection names, filtering out system collections if necessary
        collections = get_db().list_collection_names()
        # Filter out system collections and schema collections
        collections = [c for c in collections if not c.startswith('system.') and not c.endswith('_schema')]
        return jsonify({'success': True, 'collections': collections})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/schema/<collection>', methods=['GET'])
def get_schema(collection):
    try:
        schema_col = get_db()[f"{collection}_schema"]
        schema_docs = list(schema_col.find({}, {'_id': 0}).sort("col_index", 1))
        return jsonify({'success': True, 'schema': schema_docs})
    except Exception as e:
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/dashboard')
def dashboard():
    """Serves the Guest Client Dashboard"""
    response = send_from_directory('.', 'dashboard.html')
    response.headers['Cache-Control'] = 'no-cache, no-store, must-revalidate'
    response.headers['Pragma'] = 'no-cache'
    response.headers['Expires'] = '0'
    return response

@app.route('/api/guest-client-collections', methods=['GET'])
def get_guest_client_collections():
    """Returns all guest client collection data for editing"""
    try:
        db_inst = get_db()
        collection_name = request.args.get('collection', 'guest_profiles')
        page = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', 20))
        skip = (page - 1) * limit
        
        cursor = db_inst[collection_name].find({}).skip(skip).limit(limit)
        docs = list(cursor)
        total = db_inst[collection_name].count_documents({})
        
        for doc in docs:
            doc['_id'] = str(doc['_id'])
        
        # Get column order from metadata
        column_order = []
        col_order_doc = db_inst['column_order'].find_one({'collection': collection_name})
        if col_order_doc:
            column_order = col_order_doc.get('columns', [])
        else:
            # Fallback: extract column order from first document or use predefined for reservation_details
            if collection_name == 'reservation_details':
                column_order = [
                    'SL NO', 'Address', 'Room Specification', 'Guests', 'Guest Name', 'Booker',
                    'Reservation ID', 'Reservation Code', 'Partner', 'Check In Date', 'Check Out Date',
                    'Amount Due', 'Paid Amount', 'No of Adults', 'No of Children', 'No of Infants',
                    'No of Male', 'No of Female', 'Email', 'Contact No', 'Company Name', 'Purpose of Travel',
                    'Monthly Rent', 'Total Rent Received', 'Cleaning Fee', 'Cleaning Paid', 'Deposit Amt', 'Deposit Paid',
                    'Account Team Comment',
                    'Notice Period', 'Minimum Stay', 'Remarks', 'Last Modified By', 'Last Updated'
                ]
            elif docs:
                column_order = [k for k in docs[0].keys() if k != '_id']
        
        return jsonify({
            'success': True,
            'collection': collection_name,
            'data': docs,
            'columns': column_order,
            'total': total,
            'page': page,
            'limit': limit,
            'totalPages': math.ceil(total / limit) if limit > 0 else 1
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/guest-client-update/<collection>/<doc_id>', methods=['POST'])
def update_guest_client_record(collection, doc_id):
    """Update a single record in guest client collections"""
    try:
        data = request.json
        db_inst = get_db()
        
        # Convert string _id to ObjectId
        try:
            oid = ObjectId(doc_id)
        except:
            return jsonify({'success': False, 'message': 'Invalid document ID'}), 400
        
        # Remove _id from update data if present
        if '_id' in data:
            del data['_id']
        
        # Calculate guest nights for revenue tracker and format dates
        if collection == 'revenue_tracker':
            # Get the current record
            current_record = db_inst[collection].find_one({'_id': oid})
            if current_record:
                # Find check-in and check-out dates
                check_in = None
                check_out = None
                guest_nights_key = None
                check_in_key = None
                check_out_key = None
                
                for key in current_record.keys():
                    if not check_in and ('check in' in key.lower() or 'checkin' in key.lower()):
                        check_in_key = key
                        check_in = data.get(key, current_record.get(key))
                    if not check_out and ('check out' in key.lower() or 'checkout' in key.lower()):
                        check_out_key = key
                        check_out = data.get(key, current_record.get(key))
                    if not guest_nights_key and ('guest night' in key.lower() or 'guest nights' in key.lower()):
                        guest_nights_key = key
                
                # Format dates to dd.mm.yyyy
                try:
                    from datetime import datetime
                    if check_in_key and check_in:
                        # Try to parse as yyyy-mm-dd first
                        try:
                            date_in = datetime.strptime(str(check_in).strip(), '%Y-%m-%d')
                            data[check_in_key] = date_in.strftime('%d.%m.%Y')
                        except ValueError:
                            pass
                    if check_out_key and check_out:
                        try:
                            date_out = datetime.strptime(str(check_out).strip(), '%Y-%m-%d')
                            data[check_out_key] = date_out.strftime('%d.%m.%Y')
                        except ValueError:
                            pass
                except Exception as e:
                    print(f"Error formatting dates: {e}")
                
                if check_in and check_out and guest_nights_key:
                    try:
                        from datetime import datetime
                        date_format = '%d.%m.%Y'
                        try:
                            date_in = datetime.strptime(str(check_in).strip(), date_format)
                            date_out = datetime.strptime(str(check_out).strip(), date_format)
                        except ValueError:
                            try:
                                date_in = datetime.strptime(str(check_in).strip(), '%Y-%m-%d')
                                date_out = datetime.strptime(str(check_out).strip(), '%Y-%m-%d')
                            except:
                                date_in = None
                                date_out = None
                        
                        if date_in and date_out:
                            diff_days = (date_out - date_in).days
                            if diff_days > 0:
                                data[guest_nights_key] = diff_days
                    except Exception as e:
                        print(f"Error calculating guest nights: {e}")

            _apply_auto_city(data)

        if collection in NAME_DEDUPE_FIELDS:
            # `data` may only carry the fields the user actually changed -
            # merge onto the stored record so name/address/date checks see
            # the record's real effective state, not just this edit's diff.
            base_record = db_inst[collection].find_one({'_id': oid}) or {}
            merged = {**base_record, **data}
            name_violation = check_name_duplicate_violation(collection, merged, exclude_id=oid, require_back_to_back=False)
            if name_violation:
                return jsonify({'success': False, 'message': name_violation}), 400

        user = _request_user(data)
        before_doc = db_inst[collection].find_one({'_id': oid}) if collection in EDIT_LOGGED_COLLECTIONS else None

        result = db_inst[collection].update_one({'_id': oid}, {'$set': data})

        if result.matched_count == 0:
            return jsonify({'success': False, 'message': 'Document not found'}), 404

        if result.modified_count > 0:
            mark_collection_updated(collection)

        if collection in ('revenue_tracker', 'reservation_details'):
            updated_doc = db_inst[collection].find_one({'_id': oid})
            if updated_doc:
                log_edit(collection, 'edit', user, oid, before=before_doc, after=updated_doc)
                sync_common_fields(collection, updated_doc, user)
                link_bookings_to_properties(user)
            # If this edit made the record identical to another one (every
            # real field the same), drop the newer of the two automatically.
            dedupe_after_save(collection, oid, user)

        return jsonify({
            'success': True,
            'message': 'Record updated successfully',
            'modified': result.modified_count
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/guest-client-add/<collection>', methods=['POST'])
def add_guest_client_record(collection):
    """Add a new record to guest client collections"""
    try:
        data = request.json
        db_inst = get_db()

        if collection == 'revenue_tracker':
            _apply_auto_city(data)

        if collection in DUPLICATE_CHECK_EXCLUDE_FIELDS:
            existing = find_exact_duplicate(collection, data)
            if existing:
                return jsonify({
                    'success': True,
                    'message': 'An identical record already exists - not creating a duplicate.',
                    'id': str(existing['_id']),
                    'duplicate': True
                })

        name_violation = check_name_duplicate_violation(collection, data)
        if name_violation:
            return jsonify({'success': False, 'message': name_violation}), 400

        result = db_inst[collection].insert_one(data)
        mark_collection_updated(collection)

        if collection in ('revenue_tracker', 'reservation_details'):
            data['_id'] = result.inserted_id
            user = _request_user(data)
            log_edit(collection, 'add', user, result.inserted_id, after=data)
            sync_common_fields(collection, data, user)
            link_bookings_to_properties(user)

        return jsonify({
            'success': True,
            'message': 'Record added successfully',
            'id': str(result.inserted_id)
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/guest-client-delete/<collection>/<doc_id>', methods=['DELETE'])
def delete_guest_client_record(collection, doc_id):
    """Delete a record from guest client collections"""
    try:
        db_inst = get_db()
        
        try:
            oid = ObjectId(doc_id)
        except:
            return jsonify({'success': False, 'message': 'Invalid document ID'}), 400
        
        before_doc = db_inst[collection].find_one({'_id': oid}) if collection in EDIT_LOGGED_COLLECTIONS else None
        result = db_inst[collection].delete_one({'_id': oid})

        if result.deleted_count == 0:
            return jsonify({'success': False, 'message': 'Document not found'}), 404

        mark_collection_updated(collection)
        log_edit(collection, 'delete', _request_user(), oid, before=before_doc)
        
        return jsonify({
            'success': True,
            'message': 'Record deleted successfully'
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': str(e)}), 500

@app.route('/api/guest-client-stats', methods=['GET'])
def get_guest_client_stats():
    """Returns comprehensive statistics for the Guest Client Dashboard"""
    try:
        db_inst = get_db()
        
        # ─── GUEST PROFILES STATS ───
        gp_col = db_inst['guest_profiles']
        gp_total = gp_col.count_documents({})
        
        # Guest Type Distribution
        guest_type_pipeline = [
            {"$match": {"Guest Type (Corp/ Family/ Student/ Intern)": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Guest Type (Corp/ Family/ Student/ Intern)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        guest_types = list(gp_col.aggregate(guest_type_pipeline))
        
        # VIP Distribution
        vip_pipeline = [
            {"$match": {"Guest Type (VIP/ Non-VIP)": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Guest Type (VIP/ Non-VIP)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        vip_types = list(gp_col.aggregate(vip_pipeline))
        
        # Guest Nationality Distribution (Top 10)
        nationality_pipeline = [
            {"$match": {"Nationality / Citizenship": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Nationality / Citizenship", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        nationalities = list(gp_col.aggregate(nationality_pipeline))
        
        # Travel Purpose Distribution
        purpose_pipeline = [
            {"$match": {"Travel Purpose (Business/Leisure)": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Travel Purpose (Business/Leisure)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        purposes = list(gp_col.aggregate(purpose_pipeline))
        
        # ─── PROPERTY LOOKUP STATS ───
        pl_col = db_inst['property_lookup']
        pl_total = pl_col.count_documents({})
        
        # Status Distribution
        status_pipeline = [
            {"$match": {"Status": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Status", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        statuses = list(pl_col.aggregate(status_pipeline))
        
        # City Distribution (Top 15)
        city_pipeline = [
            {"$match": {"City": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$City", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 15}
        ]
        cities = list(pl_col.aggregate(city_pipeline))
        
        # Own/Sublet Distribution
        own_sublet_pipeline = [
            {"$match": {"Own/Sublet": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Own/Sublet", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        own_sublet = list(pl_col.aggregate(own_sublet_pipeline))
        
        # Rooms Distribution
        rooms_pipeline = [
            {"$match": {"Rooms": {"$exists": True, "$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Rooms", "count": {"$sum": 1}}},
            {"$sort": {"_id": 1}},
            {"$limit": 10}
        ]
        rooms_dist = list(pl_col.aggregate(rooms_pipeline))
        
        # ─── REVENUE TRACKER STATS ───
        rt_col = db_inst['revenue_tracker']
        rt_total = rt_col.count_documents({})
        
        # Booking Channel Distribution
        booking_channel_pipeline = [
            {"$match": {"Booking Channel": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Booking Channel", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}},
            {"$limit": 10}
        ]
        booking_channels = list(rt_col.aggregate(booking_channel_pipeline))
        
        # Stay Type Distribution
        stay_type_pipeline = [
            {"$match": {"Stay Type (Short/Long)": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Stay Type (Short/Long)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        stay_types = list(rt_col.aggregate(stay_type_pipeline))
        
        # Purpose Distribution (Business/Leisure)
        purpose_tracker_pipeline = [
            {"$match": {"Purpose (Business/ Leisure)": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Purpose (Business/ Leisure)", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        purpose_tracker = list(rt_col.aggregate(purpose_tracker_pipeline))
        
        # Payment Status Distribution
        payment_status_pipeline = [
            {"$match": {"Payment Status": {"$type": "string", "$ne": ""}}},
            {"$group": {"_id": "$Payment Status", "count": {"$sum": 1}}},
            {"$sort": {"count": -1}}
        ]
        payment_statuses = list(rt_col.aggregate(payment_status_pipeline))
        
        return jsonify({
            'success': True,
            'guest_profiles': {
                'total': gp_total,
                'guest_types': guest_types,
                'vip_types': vip_types,
                'nationalities': nationalities,
                'purposes': purposes
            },
            'property_lookup': {
                'total': pl_total,
                'statuses': statuses,
                'cities': cities,
                'own_sublet': own_sublet,
                'rooms_dist': rooms_dist
            },
            'revenue_tracker': {
                'total': rt_total,
                'booking_channels': booking_channels,
                'stay_types': stay_types,
                'purposes': purpose_tracker,
                'payment_statuses': payment_statuses
            }
        })
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({'success': False, 'message': str(e)}), 500

# ============================================
# MORTGAGE REGISTER ENDPOINTS
# ============================================

@app.route('/upload_mortgage_register', methods=['POST'])
def upload_mortgage_register():
    """Upload Own Property Purchase & Mortgage Register from Excel"""
    if 'file' not in request.files:
        return jsonify({"success": False, "message": "No file uploaded."}), 400
        
    file = request.files['file']
    if file.filename == '':
        return jsonify({"success": False, "message": "No file selected."}), 400
        
    try:
        from mortgage_register_processor import MortgageRegisterProcessor
        import tempfile
        
        # Save uploaded file temporarily
        with tempfile.NamedTemporaryFile(delete=False, suffix='.xlsx') as tmp:
            file.save(tmp.name)
            tmp_path = tmp.name
        
        # Process the file
        processor = MortgageRegisterProcessor(tmp_path)
        records = processor.process_register()
        
        if records:
            # Clear existing and insert new
            db_inst = get_db()
            db_inst['mortgage_register'].delete_many({})
            result = db_inst['mortgage_register'].insert_many(records)
            
            # Clean up
            os.remove(tmp_path)
            
            return jsonify({
                "success": True,
                "message": f"Success! Uploaded {len(records)} properties to mortgage_register",
                "count": len(records)
            })
        else:
            os.remove(tmp_path)
            return jsonify({"success": False, "message": "No valid property records found"}), 400
            
    except Exception as e:
        import traceback
        print(traceback.format_exc())
        return jsonify({"success": False, "message": f"Upload Error: {str(e)}"}), 500

@app.route('/api/mortgage-register', methods=['GET'])
def get_mortgage_register():
    """Get mortgage register with filtering, sorting, and pagination"""
    try:
        page = int(request.args.get('page', 1))
        limit = int(request.args.get('limit', 10))
        sort_field = request.args.get('sort', 'Property ID')
        sort_order = int(request.args.get('order', 1))
        search = request.args.get('search', '').strip()
        city_filter = request.args.get('city', '').strip()
        canton_filter = request.args.get('canton', '').strip()
        bank_filter = request.args.get('bank', '').strip()
        financing_type_filter = request.args.get('financing_type', '').strip()
        
        skip = (page - 1) * limit
        
        db_inst = get_db()
        col = db_inst['mortgage_register']
        
        # Build query
        query = {}
        
        # Search across text fields
        if search:
            regex = re.compile(search, re.IGNORECASE)
            query['$or'] = [
                {'Property ID': {'$regex': regex}},
                {'Property Name': {'$regex': regex}},
                {'Address': {'$regex': regex}}
            ]
        
        # Filters
        if city_filter:
            query['Address'] = {'$regex': city_filter, '$options': 'i'}
        if canton_filter:
            if 'Address' in query and isinstance(query['Address'], dict):
                query['$and'] = [{'Address': query.pop('Address')}, {'Address': {'$regex': canton_filter, '$options': 'i'}}]
            else:
                query['Address'] = {'$regex': canton_filter, '$options': 'i'}
        if bank_filter:
            query['$or'] = query.get('$or', [])
            query['$or'].extend([
                {'Financing Bank': {'$regex': bank_filter, '$options': 'i'}},
                {'Financing Bank (Refi)': {'$regex': bank_filter, '$options': 'i'}}
            ])
        if financing_type_filter:
            query['Financing Type (SARON/Fixed)'] = financing_type_filter
        
        # Get total and records
        total = col.count_documents(query)
        cursor = col.find(query).sort(sort_field, sort_order).skip(skip).limit(limit)
        records = list(cursor)
        
        # Convert ObjectId to string
        for doc in records:
            doc['_id'] = str(doc['_id'])
        
        return jsonify({
            'success': True,
            'data': records,
            'total': total,
            'page': page,
            'limit': limit,
            'totalPages': math.ceil(total / limit) if limit > 0 else 1
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/mortgage-register/<doc_id>', methods=['GET'])
def get_mortgage_record(doc_id):
    """Get a single mortgage register record"""
    try:
        record = get_db()['mortgage_register'].find_one({'_id': ObjectId(doc_id)})
        if not record:
            return jsonify({'success': False, 'message': 'Record not found'}), 404
        
        record['_id'] = str(record['_id'])
        return jsonify({'success': True, 'data': record})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/mortgage-register/<doc_id>', methods=['POST'])
def update_mortgage_record(doc_id):
    """Update a mortgage register record"""
    try:
        data = request.json
        if '_id' in data:
            del data['_id']
        
        data['updated_at'] = datetime.datetime.now().isoformat()
        
        # Recalculate KPIs
        from mortgage_register_processor import MortgageRegisterProcessor
        processor = MortgageRegisterProcessor('')
        
        existing = get_db()['mortgage_register'].find_one({'_id': ObjectId(doc_id)})
        if not existing:
            return jsonify({'success': False, 'message': 'Record not found'}), 404
        
        existing.update(data)
        existing = processor.calculate_kpis(existing)
        
        result = get_db()['mortgage_register'].replace_one({'_id': ObjectId(doc_id)}, existing)
        
        if result.modified_count > 0 or result.matched_count > 0:
            return jsonify({'success': True, 'message': 'Record updated successfully.'})
        return jsonify({'success': True, 'message': 'No changes made.'})
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/mortgage-register', methods=['POST'])
def create_mortgage_record():
    """Create a new mortgage register record"""
    try:
        data = request.json
        if '_id' in data:
            del data['_id']
        
        data['record_type'] = 'own_property_mortgage_register'
        data['created_at'] = datetime.datetime.now().isoformat()
        data['updated_at'] = datetime.datetime.now().isoformat()
        
        # Calculate KPIs
        from mortgage_register_processor import MortgageRegisterProcessor
        processor = MortgageRegisterProcessor('')
        data = processor.calculate_kpis(data)
        
        result = get_db()['mortgage_register'].insert_one(data)
        
        return jsonify({
            'success': True,
            'message': 'Record created successfully.',
            'id': str(result.inserted_id)
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/mortgage-register/<doc_id>', methods=['DELETE'])
def delete_mortgage_record(doc_id):
    """Delete a mortgage register record"""
    try:
        result = get_db()['mortgage_register'].delete_one({'_id': ObjectId(doc_id)})
        
        if result.deleted_count > 0:
            return jsonify({'success': True, 'message': 'Record deleted successfully.'})
        return jsonify({'success': False, 'message': 'Record not found'}), 404
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 400

@app.route('/api/mortgage-analytics', methods=['GET'])
def get_mortgage_analytics():
    """Get portfolio analytics and KPIs"""
    try:
        col = get_db()['mortgage_register']
        
        # Portfolio Summary
        all_records = list(col.find({}))
        
        if not all_records:
            return jsonify({'success': True, 'analytics': {}})
        
        total_acquisition_cost = sum(float(r.get('Total Acquisition Cost (CHF)', 0) or 0) for r in all_records)
        total_equity = sum(float(r.get('Own Capital / Equity (CHF)', 0) or 0) for r in all_records)
        total_mortgage = sum(float(r.get('Effective Current Mortgage (CHF)', 0) or 0) for r in all_records)
        total_annual_interest = sum(float(r.get('Annual Interest Cost (CHF)', 0) or 0) for r in all_records)
        
        # Aggregate stats
        avg_ltv = sum(float(r.get('Loan-to-Value (LTV) %', 0) or 0) for r in all_records) / len(all_records) if all_records else 0
        avg_equity_pct = (total_equity / total_acquisition_cost * 100) if total_acquisition_cost > 0 else 0
        portfolio_ltv = (total_mortgage / total_acquisition_cost * 100) if total_acquisition_cost > 0 else 0
        
        # By Bank
        bank_summary = {}
        for rec in all_records:
            bank = rec.get('Financing Bank') or 'Unknown'
            if bank not in bank_summary:
                bank_summary[bank] = {
                    'count': 0,
                    'total_mortgage': 0,
                    'total_interest': 0
                }
            bank_summary[bank]['count'] += 1
            bank_summary[bank]['total_mortgage'] += float(rec.get('Effective Current Mortgage (CHF)', 0) or 0)
            bank_summary[bank]['total_interest'] += float(rec.get('Annual Interest Cost (CHF)', 0) or 0)
        
        # By Financing Type
        financing_type_summary = {}
        for rec in all_records:
            ftype = rec.get('Financing Type (SARON/Fixed)') or 'Unknown'
            if ftype not in financing_type_summary:
                financing_type_summary[ftype] = {
                    'count': 0,
                    'total_mortgage': 0,
                    'avg_rate': 0
                }
            financing_type_summary[ftype]['count'] += 1
            financing_type_summary[ftype]['total_mortgage'] += float(rec.get('Effective Current Mortgage (CHF)', 0) or 0)
        
        # Upcoming renewals (within 12 months)
        upcoming_renewals = []
        today = datetime.datetime.now()
        for rec in all_records:
            maturity = rec.get('Maturity / Renewal Date') or rec.get('Maturity / Renewal Date (Refi)')
            if maturity:
                try:
                    mat_date = pd.to_datetime(maturity, dayfirst=True)
                    if today <= mat_date <= today + datetime.timedelta(days=365):
                        upcoming_renewals.append({
                            'property_id': rec.get('Property ID'),
                            'maturity_date': maturity,
                            'days_until_renewal': (mat_date - today).days
                        })
                except:
                    pass
        
        return jsonify({
            'success': True,
            'analytics': {
                'portfolio_summary': {
                    'total_properties': len(all_records),
                    'total_acquisition_cost': round(total_acquisition_cost, 2),
                    'total_equity': round(total_equity, 2),
                    'total_mortgage': round(total_mortgage, 2),
                    'total_annual_interest': round(total_annual_interest, 2),
                    'avg_monthly_interest': round(total_annual_interest / 12, 2),
                    'avg_ltv_percent': round(avg_ltv, 2),
                    'portfolio_ltv_percent': round(portfolio_ltv, 2),
                    'avg_equity_percent': round(avg_equity_pct, 2)
                },
                'by_bank': {k: {
                    'count': v['count'],
                    'total_mortgage': round(v['total_mortgage'], 2),
                    'total_annual_interest': round(v['total_interest'], 2)
                } for k, v in bank_summary.items()},
                'by_financing_type': {k: {
                    'count': v['count'],
                    'total_mortgage': round(v['total_mortgage'], 2)
                } for k, v in financing_type_summary.items()},
                'upcoming_renewals': sorted(upcoming_renewals, key=lambda x: x['days_until_renewal'])[:10]
            }
        })
    except Exception as e:
        return jsonify({'success': False, 'error': str(e)}), 500

if __name__ == '__main__':
    print(f"=====================================")
    print(f" Sinha's GmbH Portal Backend Started ")
    print(f"=====================================")
    print(f" Connected DB: {MONGO_URI}")
    print(f" Dashboard is live at: http://localhost:5000")
    # Run the server on port 5000
    app.run(port=5000, debug=True)
