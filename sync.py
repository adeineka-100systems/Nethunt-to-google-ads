"""
NetHunt -> Google Ads: коригування конверсій "Prom Purchase (Ads tag)" для izovata.pro

Логіка:
  - Лід (Leads) з Order id перейшов у етап "Відхилено"   -> RETRACT (конверсія видаляється)
  - Угода (В2С угоди), пов'язана з лідом, має Бюджет і він змінився
                                                           -> RESTATE (цінність = Бюджет)
    Етап угоди не враховується ("Втрачена угода" не видаляється).
  - Після RETRACT замовлення більше не чіпаємо.

Коригування записуються в Google Таблицю (аркуш "upload" - журнал) і відправляються напряму
в Google Ads API (ConversionAdjustmentUploadService) від імені того ж сервісного акаунта.
Колонка "Sent to Ads" у "upload": час відправки або помилка. Рядки без позначки
(наприклад, поки сервісному акаунту ще не дали доступ до кабінету) відправляються наступним запуском.
Стан (що вже відправлено) зберігається в аркуші "state", а не в репозиторії.

Змінні середовища (GitHub Secrets):
  NETHUNT_EMAIL, NETHUNT_API_KEY  - доступ до NetHunt
  GOOGLE_SA_JSON                  - JSON-ключ сервісного акаунта Google (таблиця + Google Ads API)
  SHEET_ID                        - ID Google Таблиці
  GOOGLE_ADS_CUSTOMER_ID          - необов'язково, за замовчуванням 6514390191 (M / Izovata.pro)
  GOOGLE_ADS_API_VERSION          - необов'язково, напр. v25 (інакше пробуємо кілька останніх)
"""
import json
import os
import re
from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import gspread
import requests
from google.auth.transport.requests import Request as GoogleAuthRequest
from google.oauth2 import service_account

LEADS_FOLDER_ID = "66222a15ab47d5633b86611e"  # Leads
DEALS_FOLDER_ID = "62a208e4331b7b685df23e2d"  # В2С угоди
SOURCE_MATCH = "izovat"
CONVERSION_NAME = "Prom Purchase (Ads tag)"
CURRENCY = "UAH"
TZ = ZoneInfo("Europe/Kiev")
MIN_AGE_HOURS = 24   # Google радить коригувати не раніше ніж через 24 год
MAX_AGE_DAYS = 54    # коригування можливі до 55 днів
LEAD_REJECTED = "Відхилено"
F_ORDER_ID = "Order id"
F_SOURCE = "Джерело"
F_STAGE = "Етап"
F_BUDGET = "Бюджет"
F_DEAL_LEAD_LINK = "Пов'язані записи"

API = "https://nethunt.com/api/v1/zapier"
STATE_HEADER = ["Order ID", "Lead ID", "Lead created", "Status", "Value", "Changed at", "Pending"]
UPLOAD_HEADER = ["Order ID", "Conversion Name", "Adjustment Time", "Adjustment Type",
                 "Adjusted Value", "Adjusted Value Currency", "Sent to Ads"]
ADS_CUSTOMER_ID = re.sub(r"\D", "", os.environ.get("GOOGLE_ADS_CUSTOMER_ID", "") or "6514390191")
ADS_API_VERSIONS = [v for v in [os.environ.get("GOOGLE_ADS_API_VERSION", "").strip()] if v] or \
    ["v25", "v24", "v23", "v22", "v21"]
ADS_SCOPE = "https://www.googleapis.com/auth/adwords"


# ---------------- NetHunt ----------------

def nh_get(path, params=None):
    r = requests.get(f"{API}/{path}", params=params, timeout=60,
                     auth=(os.environ["NETHUNT_EMAIL"], os.environ["NETHUNT_API_KEY"]))
    if r.status_code >= 300:
        raise RuntimeError(f"NetHunt {r.status_code}: {r.text[:300]}")
    return r.json()


def rec_id(r):
    return r.get("recordId") or r.get("id")


def parse_dt(v):
    if isinstance(v, (int, float)):
        return datetime.fromtimestamp(v / 1000, timezone.utc)
    return datetime.fromisoformat(str(v).replace("Z", "+00:00"))


def fetch_updated(folder_id, since):
    """Записи, змінені після since (ISO), з пагінацією."""
    out, seen, cursor = [], set(), since
    for _ in range(50):
        page = nh_get(f"triggers/updated-record/{folder_id}", {"since": cursor, "limit": 100})
        fresh = [r for r in page if (rec_id(r), str(r.get("updatedAt"))) not in seen]
        for r in fresh:
            seen.add((rec_id(r), str(r.get("updatedAt"))))
            out.append(r)
        if len(page) < 100 or not fresh:
            break
        cursor = max_updated(page)
    return out


def find_record(folder_id, record_id):
    res = nh_get(f"searches/find-record/{folder_id}", {"recordId": record_id})
    if isinstance(res, list):
        return res[0] if res else None
    return res


def max_updated(rs):
    return max(parse_dt(r["updatedAt"]) for r in rs).isoformat()


# ---------------- утиліти ----------------

def first_str(v):
    if isinstance(v, list):
        return first_str(v[0]) if v else ""
    return "" if v is None else str(v).strip()


def to_num(v):
    s = re.sub(r"[^\d.,-]", "", str(v if v is not None else "")).replace(",", ".")
    try:
        return float(s)
    except ValueError:
        return 0.0


def matches_source(fields):
    vals = fields.get(F_SOURCE) or []
    vals = vals if isinstance(vals, list) else [vals]
    return any(SOURCE_MATCH in str(x.get("name", x) if isinstance(x, dict) else x).lower() for x in vals)


def linked_ids(v):
    vals = v if isinstance(v, list) else ([v] if v else [])
    ids = [(x.get("recordId") or x.get("id")) if isinstance(x, dict) else str(x) for x in vals]
    return [i for i in ids if i and re.fullmatch(r"[0-9a-fA-F]{24}", i)]


# ---------------- Google Sheets ----------------

def open_sheet():
    gc = gspread.service_account_from_dict(json.loads(os.environ["GOOGLE_SA_JSON"]))
    ss = gc.open_by_key(os.environ["SHEET_ID"])

    def ws(name, header):
        try:
            w = ss.worksheet(name)
        except gspread.WorksheetNotFound:
            w = ss.add_worksheet(name, rows=1000, cols=len(header))
        if w.row_values(1) != header:
            w.update(range_name="A1", values=[header])
        return w

    return (ws("state", STATE_HEADER), ws("upload", UPLOAD_HEADER),
            ws("meta", ["key", "value"]), ws("log", ["Time", "Message"]))


def load_meta(w):
    return {r[0]: r[1] for r in w.get_all_values()[1:] if len(r) >= 2}


def save_meta(w, meta):
    w.batch_clear(["A2:B100"])
    if meta:
        w.update(range_name="A2", values=[[k, v] for k, v in meta.items()])


def load_state(w):
    st = {}
    for r in w.get_all_values()[1:]:
        if not r or not r[0]:
            continue
        r = r + [""] * (7 - len(r))
        st[r[0]] = {"orderId": r[0], "leadId": r[1], "created": r[2], "status": r[3],
                    "value": to_num(r[4]), "changedAt": r[5], "pending": r[6] == "TRUE"}
    return st


def save_state(w, st):
    rows = [[s["orderId"], s["leadId"], s["created"], s["status"], s["value"],
             s["changedAt"], "TRUE" if s["pending"] else "FALSE"] for s in st.values()]
    w.batch_clear(["A2:G10000"])
    if rows:
        w.update(range_name="A2", values=rows, value_input_option="RAW")


# ---------------- Google Ads API ----------------

class AdsClient:
    def __init__(self):
        info = json.loads(os.environ["GOOGLE_SA_JSON"])
        self.creds = service_account.Credentials.from_service_account_info(info, scopes=[ADS_SCOPE])
        self.version = None
        self.action = None

    def _headers(self):
        if not self.creds.valid:
            self.creds.refresh(GoogleAuthRequest())
        return {"Authorization": f"Bearer {self.creds.token}", "Content-Type": "application/json"}

    def _post(self, path, body):
        """POST до першої версії API, яка існує (404 = версії немає)."""
        versions = [self.version] if self.version else ADS_API_VERSIONS
        last = None
        for v in versions:
            r = requests.post(f"https://googleads.googleapis.com/{v}/customers/{ADS_CUSTOMER_ID}{path}",
                              headers=self._headers(), json=body, timeout=60)
            if r.status_code == 404 and not self.version:
                last = r
                continue
            self.version = v
            return r
        return last

    def conversion_action(self):
        if self.action:
            return self.action
        name = CONVERSION_NAME.replace("'", "\\'")
        r = self._post("/googleAds:search", {"query": (
            "SELECT conversion_action.resource_name, conversion_action.name FROM conversion_action "
            f"WHERE conversion_action.name = '{name}'")})
        if r is None or r.status_code >= 300:
            raise AdsError(r)
        rows = r.json().get("results") or []
        if not rows:
            raise RuntimeError(f"У Google Ads немає дії-конверсії '{CONVERSION_NAME}'")
        self.action = rows[0]["conversionAction"]["resourceName"]
        return self.action

    def upload(self, rows):
        """rows: рядки аркуша upload. Повертає список результатів (None = успіх, інакше текст помилки)."""
        action = self.conversion_action()
        adjustments = []
        for r in rows:
            a = {"conversionAction": action, "orderId": r[0],
                 "adjustmentType": "RETRACTION" if r[3] == "RETRACT" else "RESTATEMENT",
                 "adjustmentDateTime": ads_time(r[2])}
            if r[3] != "RETRACT":
                a["restatementValue"] = {"adjustedValue": to_num(r[4]), "currencyCode": r[5] or CURRENCY}
            adjustments.append(a)
        resp = self._post(":uploadConversionAdjustments",
                          {"conversionAdjustments": adjustments, "partialFailure": True})
        if resp is None or resp.status_code >= 300:
            raise AdsError(resp)
        body = resp.json()
        errors = {}
        for d in ((body.get("partialFailureError") or {}).get("details") or []):
            for e in (d.get("errors") or []):
                idx = None
                for el in ((e.get("location") or {}).get("fieldPathElements") or []):
                    if el.get("fieldName") == "conversion_adjustments" and "index" in el:
                        idx = el["index"]
                if idx is not None:
                    errors[idx] = (e.get("message") or json.dumps(e.get("errorCode")))[:200]
        if not errors and (body.get("partialFailureError") or {}).get("message"):
            msg = body["partialFailureError"]["message"][:200]
            return [msg] * len(rows)
        return [errors.get(i) for i in range(len(rows))]


class AdsError(Exception):
    def __init__(self, resp):
        self.status = getattr(resp, "status_code", None)
        try:
            text = json.dumps(resp.json(), ensure_ascii=False)
        except Exception:
            text = getattr(resp, "text", "") or "no response"
        super().__init__(f"Google Ads API {self.status}: {text[:500]}")


def ads_time(sheet_time):
    """'2026-11-28 12:22:10+0200' -> '2026-11-28 12:22:10+02:00'"""
    d = datetime.strptime(sheet_time, "%Y-%m-%d %H:%M:%S%z")
    return d.isoformat(sep=" ")


def send_to_ads(w_upload, now):
    """Відправляє в Google Ads рядки аркуша upload без позначки 'Sent to Ads'."""
    all_rows = [(r + [""] * 7)[:7] for r in w_upload.get_all_values()[1:]]
    todo = [i for i, r in enumerate(all_rows) if r[0] and not r[6]]
    if not todo:
        return "ads: nothing to send"
    stamp = now.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S")
    try:
        results = AdsClient().upload([all_rows[i] for i in todo])
    except AdsError as e:
        # немає доступу (сервісний акаунт ще не схвалили) тощо: рядки лишаються в черзі
        print(str(e))
        return f"ads: not sent ({e.status}), {len(todo)} waiting"
    except Exception as e:  # мережа, ключ тощо - не ламаємо решту синхронізації
        print(f"Google Ads: {type(e).__name__}: {e}")
        return f"ads: not sent ({type(e).__name__}), {len(todo)} waiting"
    for i, err in zip(todo, results):
        all_rows[i][6] = f"sent {stamp}" if err is None else f"error {stamp}: {err}"
    w_upload.update(range_name="G2", values=[[r[6]] for r in all_rows], value_input_option="RAW")
    ok = sum(1 for e in results if e is None)
    return f"ads: sent {ok}, errors {len(results) - ok}"


# ---------------- основна логіка ----------------

def new_state(order_id, lead_id, created):
    created_dt = parse_dt(created) if created else datetime.now(timezone.utc)
    return {"orderId": order_id, "leadId": lead_id, "created": created_dt.isoformat(),
            "status": "", "value": 0.0, "changedAt": "", "pending": False}


def main():
    w_state, w_upload, w_meta, w_log = open_sheet()
    meta = load_meta(w_meta)
    state = load_state(w_state)
    now = datetime.now(timezone.utc)
    default_since = (now - timedelta(days=MAX_AGE_DAYS)).isoformat()

    # 1. Ліди: нові Order id; "Відхилено" -> RETRACT
    leads = fetch_updated(LEADS_FOLDER_ID, meta.get("leadsSince", default_since))
    for r in leads:
        f = r.get("fields") or {}
        order_id = first_str(f.get(F_ORDER_ID))
        if not order_id or not matches_source(f):
            continue
        s = state.get(order_id) or new_state(order_id, rec_id(r), r.get("createdAt"))
        if first_str(f.get(F_STAGE)) == LEAD_REJECTED and s["status"] != "RETRACT":
            s.update(status="RETRACT", value=0.0, changedAt=now.isoformat(), pending=True)
        state[order_id] = s
    if leads:
        meta["leadsSince"] = max_updated(leads)

    # 2. Угоди: бюджет змінився -> RESTATE
    deals = fetch_updated(DEALS_FOLDER_ID, meta.get("dealsSince", default_since))
    for d in deals:
        f = d.get("fields") or {}
        if not matches_source(f):
            continue
        budget = to_num(f.get(F_BUDGET))
        for lead_id in linked_ids(f.get(F_DEAL_LEAD_LINK)):
            lead = find_record(LEADS_FOLDER_ID, lead_id)
            if not lead:
                continue
            order_id = first_str((lead.get("fields") or {}).get(F_ORDER_ID))
            if not order_id:
                continue
            s = state.get(order_id) or new_state(order_id, lead_id, lead.get("createdAt"))
            if budget > 0 and s["status"] != "RETRACT" and budget != s["value"]:
                s.update(status="RESTATE", value=budget, changedAt=now.isoformat(), pending=True)
            state[order_id] = s
    if deals:
        meta["dealsSince"] = max_updated(deals)

    # 3. Готові коригування -> upload
    adj_time = now.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S%z")
    rows = []
    for s in state.values():
        if not s["pending"]:
            continue
        age_h = (now - parse_dt(s["created"])).total_seconds() / 3600
        if age_h < MIN_AGE_HOURS:
            continue  # чекаємо наступного запуску
        if age_h > MAX_AGE_DAYS * 24:
            s["pending"] = False
            continue
        if s["status"] == "RETRACT":
            rows.append([s["orderId"], CONVERSION_NAME, adj_time, "RETRACT", "", "", ""])
        else:
            rows.append([s["orderId"], CONVERSION_NAME, adj_time, "RESTATE", f"{s['value']:.2f}", CURRENCY, ""])
        s["pending"] = False

    # старі рядки (>55 днів) прибираємо
    existing = w_upload.get_all_values()[1:]
    cutoff = now - timedelta(days=55)
    keep = [(r + [""] * 7)[:7] for r in existing if r and r[0] and _row_time(r) >= cutoff]
    all_rows = keep + rows
    w_upload.batch_clear(["A2:G100000"])
    if all_rows:
        w_upload.update(range_name="A2", values=all_rows, value_input_option="RAW")

    save_state(w_state, state)
    save_meta(w_meta, meta)
    ads_msg = send_to_ads(w_upload, now)
    msg = f"leads={len(leads)} deals={len(deals)} new_adjustments={len(rows)} {ads_msg}"
    w_log.append_row([now.astimezone(TZ).strftime("%Y-%m-%d %H:%M:%S"), msg])
    print(msg)


def _row_time(r):
    try:
        return datetime.strptime(r[2], "%Y-%m-%d %H:%M:%S%z")
    except (ValueError, IndexError):
        return datetime.now(timezone.utc)


if __name__ == "__main__":
    main()
