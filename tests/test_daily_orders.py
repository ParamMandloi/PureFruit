"""Smoke tests for daily ordering on the single live site. Run via GitHub Actions."""
import importlib
import os
import tempfile
import unittest
from unittest.mock import patch
from datetime import date, datetime, time, timedelta
from zoneinfo import ZoneInfo

TEMP_DIR = tempfile.TemporaryDirectory()
os.environ["DATABASE_PATH"] = os.path.join(TEMP_DIR.name, "orders.sqlite")
os.environ["SECRET_KEY"] = "test-secret-not-for-production"
os.environ["ADMIN_PASSWORD"] = "staff-test-password"
# Legacy provider tests explicitly exercise OTP mode; production defaults to no OTP.
os.environ["PUREFRUIT_ORDER_MODE"] = "otp"
os.environ.pop("TELEGRAM_BOT_TOKEN", None)
os.environ.pop("TELEGRAM_CHAT_ID", None)

app_module = importlib.import_module("app")
from daily_orders import (MAX_DAILY_ORDERS, slots_for_date, build_order_qr_uri,
                          build_phonepe_payment_uri, REQUESTED_TEST_CLEANUP_REFS,
                          retire_screenshot_test_orders)

app = app_module.app


def next_weekday(day):
    while day.weekday() >= 5:
        day += timedelta(days=1)
    return day


class DailyOrdersTest(unittest.TestCase):
    def setUp(self):
        self.client = app.test_client()
        self.delivery_date = next_weekday(app_module.now_ist().date() + timedelta(days=1))
        self.service_date = self.delivery_date.isoformat()
        with app_module.get_db() as con:
            con.execute("DELETE FROM daily_order_provenance")
            con.execute("DELETE FROM daily_verified_devices")
            con.execute("DELETE FROM daily_order_verification_audit")
            con.execute("DELETE FROM daily_orders")
            con.execute("DELETE FROM daily_customer_devices")
            con.execute("DELETE FROM daily_customers")
            con.execute("DELETE FROM daily_menus")
            con.execute("""INSERT INTO daily_menus (service_date,juice,unit_price,is_open,updated_at)
                         VALUES (?,?,?,?,?)""",
                        (self.service_date, "Pineapple", 99, 0, "test-menu-v1"))

    def open_menu(self):
        with app_module.get_db() as con:
            con.execute("UPDATE daily_menus SET is_open=1 WHERE service_date=?", (self.service_date,))

    def form_fields(self):
        response = self.client.get("/order")
        self.assertEqual(response.status_code, 200)
        with self.client.session_transaction() as sess:
            return {
                "csrf_token": sess["csrf_token"],
                "nonce": sess["daily_nonce"],
                "delivery_option": self.service_date + "|morning",
                "portions": "3",
                "building_flat": "Tower B / 1204",
                "customer_name": "Ananya Sharma",
                "customer_mobile": "9876543210",
            }

    def staff_login(self):
        with self.client.session_transaction() as sess:
            sess["staff_logged_in"] = True
            sess["csrf_token"] = "staff-test-csrf"
        return "staff-test-csrf"

    def seed_orders(self, quantity):
        with app_module.get_db() as con:
            for i in range(quantity):
                con.execute("""INSERT INTO daily_orders
                    (order_ref,nonce,created_at,service_date,juice,portions,unit_price,
                     total_price,delivery_slot,building_flat,updated_at,name,phone)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (f"TEST-{i}", f"nonce-{i}", "2026-11-22T09:00:00", self.service_date,
                     "Pineapple", 1, 99, 99, "morning", "Tower A / 104", "2026-11-22T09:00:00",
                     "Sample Daily Customer", "9876543210"))

    def test_closed_form_cannot_submit(self):
        fields = self.form_fields()
        response = self.client.post("/order", data=fields)
        self.assertEqual(response.status_code, 409)

    def test_order_saved_and_remembers_customer_without_whatsapp_chat(self):
        self.open_menu()
        fields = self.form_fields()
        response = self.client.post("/order", data=fields, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        self.assertIn("/daily/thanks/", response.headers["Location"])
        self.assertIn("purefruit_daily_device=", response.headers.get("Set-Cookie", ""))
        with app_module.get_db() as con:
            orders = con.execute("SELECT * FROM daily_orders").fetchall()
            customers = con.execute("SELECT * FROM daily_customers").fetchall()
        self.assertEqual(len(orders), 1)
        self.assertEqual(len(customers), 1)
        self.assertEqual(orders[0]["total_price"], 297)
        self.assertEqual(orders[0]["name"], "Ananya Sharma")
        self.assertEqual(orders[0]["phone"], "9876543210")
        self.assertEqual(orders[0]["payment_status"], "unpaid")
        self.assertEqual(orders[0]["order_type"], "actual")
        self.assertEqual(orders[0]["building_flat"], "Tower B / 1204")
        thanks = self.client.get(response.headers["Location"])
        self.assertIn(b"Order request received", thanks.data)
        self.assertIn(b"Thank you for ordering!", thanks.data)
        self.assertEqual(orders[0]["customer_verification"], "pending")
        with app_module.get_db() as con:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM daily_order_provenance"
            ).fetchone()[0], 1)
        # A repeated POST with the same nonce never creates a duplicate.
        repeat = self.client.post("/order", data=fields)
        self.assertEqual(repeat.status_code, 303)
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_orders").fetchone()[0], 1)
        # Next visit on same browser: details prefilled and hidden until Change is tapped.
        again = self.client.get("/order")
        self.assertIn(b"Ordering as", again.data)
        self.assertIn(b"Ananya Sharma", again.data)
        self.assertIn(b'value="9876543210"', again.data)


    def test_default_frictionless_first_order_has_no_sms_and_needs_staff_review(self):
        self.open_menu()
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless",
                                     "MSG91_AUTH_KEY":"test-authkey",
                                     "MSG91_WIDGET_ID":"test-widget"}), patch("daily_orders.requests.post") as send:
            self.assertIn(b"No OTP or advance payment needed",self.client.get("/order").data)
            fields=self.form_fields()
            placed=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            self.assertEqual(send.call_count,0)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            thanks=self.client.get(placed.headers["Location"])
            self.assertIn(b"Thank you for ordering!",thanks.data)
            self.assertNotIn(b"Enter SMS verification code",thanks.data)
            self.assertNotIn(b"Resend SMS code",thanks.data)
            self.assertNotIn(b"YOUR GAME IS OVER",thanks.data)
            with app_module.get_db() as con:
                row=con.execute(
                    "SELECT otp_required,customer_verification,risk_level FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
                self.assertEqual(tuple(row),(0,"pending",""))
            self.staff_login()
            self.assertEqual(self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":"staff-test-csrf","status":"preparing",
                      "date":self.service_date}).status_code,409)
            confirmed=self.client.post("/staff/daily/order/"+ref+"/customer-verification",
                data={"csrf_token":"staff-test-csrf","action":"verify","method":"phone_call",
                      "confirmed":"yes"})
            self.assertEqual(confirmed.status_code,302)
            with app_module.get_db() as con:
                saved=con.execute(
                    "SELECT verified_at,expires_at FROM daily_verified_devices WHERE phone=?",
                    ("9876543210",)).fetchone()
                self.assertIsNotNone(saved)
                self.assertGreater((datetime.fromisoformat(saved["expires_at"])-
                                    datetime.fromisoformat(saved["verified_at"])).days,170)
            newfields=self.form_fields()
            reordered=self.client.post("/order",data=newfields,follow_redirects=False)
            nextref=reordered.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                returned=con.execute(
                    "SELECT customer_verification,customer_verified_via,otp_required FROM daily_orders WHERE order_ref=?",
                    (nextref,)).fetchone()
                self.assertEqual(tuple(returned),("verified","trusted_device",0))
            self.assertEqual(send.call_count,0)


    def seed_genuine_historical_deliveries(self, count=2):
        """Build old real-delivery signals bound to this same browser."""
        import hashlib
        from daily_orders import COOKIE_NAME
        self.open_menu()
        placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
        self.assertEqual(placed.status_code,303)
        ref=placed.headers["Location"].rsplit("/",1)[-1]
        with app_module.get_db() as con:
            tag=con.execute(
                "SELECT device_tag FROM daily_order_provenance WHERE order_ref=?",
                (ref,)).fetchone()["device_tag"]
            for i in range(count):
                history_ref=f"PAST-DELIVERY-{i}"
                stamp=(app_module.now_ist()-timedelta(days=10+i)).isoformat(timespec="seconds")
                history_date=(self.delivery_date-timedelta(days=10+i)).isoformat()
                con.execute("""INSERT INTO daily_orders
                    (order_ref,nonce,created_at,service_date,juice,portions,
                    unit_price,total_price,delivery_slot,building_flat,updated_at,
                    name,phone,status,customer_verification)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (history_ref,f"old-delivery-nonce-{i}",stamp,history_date,
                     "Pineapple",1,99,99,"morning","Tower B / 1204",stamp,
                     "Ananya Sharma","9876543210","delivered","legacy"))
                con.execute("""INSERT INTO daily_order_provenance
                    (order_ref,created_at,device_tag,network_tag,agent_tag)
                    VALUES (?,?,?,?,?)""",
                    (history_ref,stamp,tag,"old-network","old-browser"))
        return ref

    def test_old_regular_with_two_completed_delivery_days_no_confirmation_needed(self):
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            self.seed_genuine_historical_deliveries()
            fields=self.form_fields()
            second=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(second.status_code,303)
            ref=second.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                record=con.execute("""SELECT customer_verification,customer_verified_via,
                    otp_required,risk_level FROM daily_orders WHERE order_ref=?""",
                    (ref,)).fetchone()
                self.assertEqual(tuple(record),("verified","repeat_deliveries",0,""))
                trusted_count=con.execute(
                    "SELECT COUNT(*) FROM daily_verified_devices WHERE phone=?",
                    ("9876543210",)).fetchone()[0]
                self.assertEqual(trusted_count,1)
            csrf=self.staff_login()
            page=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"REGULAR CUSTOMER",page.data)
            self.assertIn(b"NO CONFIRMATION NEEDED",page.data)
            self.assertIn(b"multiple past doorstep deliveries",page.data)
            self.assertEqual(self.client.post(
                "/staff/daily/order/"+ref+"/status",data={
                    "csrf_token":csrf,"date":self.service_date,
                    "status":"preparing"}).status_code,302)

    def test_known_customer_on_different_browser_or_flat_must_still_confirm(self):
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            self.seed_genuine_historical_deliveries()
            different=app.test_client()
            page=different.get("/order")
            with different.session_transaction() as sess:
                fields={
                    "csrf_token":sess["csrf_token"],
                    "nonce":sess["daily_nonce"],
                    "delivery_option":self.service_date+"|morning",
                    "portions":"1","customer_name":"Ananya Sharma",
                    "customer_mobile":"9876543210","building_flat":"Tower B / 1204",
                }
            posted=different.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(posted.status_code,303)
            with app_module.get_db() as con:
                other=con.execute("SELECT customer_verification FROM daily_orders WHERE order_ref=?",
                    (posted.headers["Location"].rsplit("/",1)[-1],)).fetchone()
                self.assertEqual(other["customer_verification"],"pending")
            changed_fields=self.form_fields()
            changed_fields["building_flat"]="Tower C / 903"
            changed=self.client.post("/order",data=changed_fields,follow_redirects=False)
            self.assertEqual(changed.status_code,303)
            with app_module.get_db() as con:
                altered=con.execute("SELECT customer_verification FROM daily_orders WHERE order_ref=?",
                    (changed.headers["Location"].rsplit("/",1)[-1],)).fetchone()
                self.assertEqual(altered["customer_verification"],"pending")

    def test_paid_confirmed_subscription_regular_is_recognized_with_same_browser(self):
        import hashlib
        from daily_orders import REVIEW_SUBSCRIPTION_REF
        sub_token="b"*64
        sub_hash=hashlib.sha256(sub_token.encode("ascii")).hexdigest()
        subref="PAID-REAL-REGULAR-001"
        stamp=app_module.now_ist().isoformat(timespec="seconds")
        with app_module.get_db() as con:
            con.execute("""INSERT INTO orders (
                order_ref,created_at,name,phone,tower,flat,plan_days,price,
                delivery_slot,start_date,status,payment_status,updated_at,payment_method
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (subref,stamp,"Ananya Sharma","9876543210","Tower B","1204",5,475,
                 "morning",self.service_date,"completed","paid",stamp,"upi_qr"))
            con.execute("""INSERT INTO customer_order_devices
                (order_ref,device_hash,linked_at) VALUES (?,?,?)""",
                (subref,sub_hash,stamp))
        try:
            self.open_menu()
            self.client.set_cookie("purefruit_customer_device",sub_token)
            with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
                r=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
                self.assertEqual(r.status_code,303)
                ref=r.headers["Location"].rsplit("/",1)[-1]
                with app_module.get_db() as con:
                    row=con.execute("""SELECT customer_verification,customer_verified_via
                        FROM daily_orders WHERE order_ref=?""",(ref,)).fetchone()
                self.assertEqual(tuple(row),("verified","paid_subscription"))
        finally:
            with app_module.get_db() as con:
                con.execute("DELETE FROM customer_order_devices WHERE order_ref=?",(subref,))
                con.execute("DELETE FROM orders WHERE order_ref=?",(subref,))

    def test_staff_verification_queues_independent_of_payment_state(self):
        self.open_menu()
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            r=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            ref=r.headers["Location"].rsplit("/",1)[-1]
            csrf=self.staff_login()
            self.assertEqual(self.client.post(
                "/staff/daily/order/"+ref+"/customer-verification",
                data={"csrf_token":csrf,"action":"verify","method":"phone_call",
                      "confirmed":"yes"}).status_code,302)
            returned=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            goodref=returned.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                con.execute("""UPDATE daily_orders SET payment_status='paid',payment_method='cash'
                    WHERE order_ref=?""",(goodref,))
            unknown=app.test_client()
            unknown.get("/order")
            with unknown.session_transaction() as sess:
                fields={"csrf_token":sess["csrf_token"],"nonce":sess["daily_nonce"],
                        "delivery_option":self.service_date+"|morning",
                        "portions":"1","customer_name":"Unknown Person",
                        "customer_mobile":"9876543299","building_flat":"Tower D / 100"}
            other=unknown.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(other.status_code,303)
            required=other.headers["Location"].rsplit("/",1)[-1]
            ready=self.client.get("/staff?date="+self.service_date+"&verification=ready")
            self.assertIn(b"READY",ready.data)
            self.assertIn(goodref.encode(),ready.data)
            self.assertNotIn(required.encode(),ready.data)
            needed=self.client.get("/staff?date="+self.service_date+"&verification=needed")
            self.assertIn(b"FIRST ORDER",needed.data)
            self.assertIn(required.encode(),needed.data)
            self.assertNotIn(goodref.encode(),needed.data)
            self.assertIn(b'name="verification"',needed.data)
            self.assertIn(b"Regulars",self.client.get("/staff?date="+self.service_date).data)



    def test_authenticated_staff_assisted_order_multiple_flats_no_browser_fraud(self):
        self.open_menu()
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}):
            dashboard=self.staff_login()
            page=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"Place order for customer",page.data)
            enabled=self.client.post("/staff/daily/assisted/start",
                data={"csrf_token":dashboard},follow_redirects=False)
            self.assertEqual(enabled.status_code,303)
            self.assertIn("/order",enabled.headers["Location"])
            entry=self.client.get("/order")
            self.assertIn(b"STAFF ORDER",entry.data)
            self.assertIn(b"ON BEHALF OF A CUSTOMER",entry.data)
            self.assertNotIn(b"Ordering as",entry.data)
            for i in range(4):
                fields=self.form_fields()
                fields["customer_name"]="Customer "+str(i)
                fields["customer_mobile"]="98765432"+str(10+i)
                fields["building_flat"]="Tower "+chr(65+i)+" / "+str(101+i)
                posted=self.client.post("/order",data=fields,follow_redirects=False)
                self.assertEqual(posted.status_code,303)
                ref=posted.headers["Location"].rsplit("/",1)[-1]
                with app_module.get_db() as con:
                    order=con.execute("""SELECT customer_verification,
                        customer_verified_via,order_source,risk_level,otp_required
                        FROM daily_orders WHERE order_ref=?""",(ref,)).fetchone()
                    self.assertEqual(tuple(order),
                        ("verified","staff_assisted","staff_assisted","",0))
                    self.assertEqual(con.execute(
                        "SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],0)
                    self.assertEqual(con.execute(
                        "SELECT COUNT(*) FROM daily_customer_devices").fetchone()[0],0)
            self.staff_login()
            orders=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"Staff placed on customer",orders.data)
            self.assertIn(b"NO FURTHER CALL",orders.data)
            self.assertNotIn(b"SECURITY HOLD",orders.data.split(b'class="scroll-table"')[-1])

    def test_staff_assisted_mode_can_only_be_activated_with_staff_csrf(self):
        self.open_menu()
        self.assertEqual(self.client.post("/staff/daily/assisted/start").status_code,302)
        self.assertNotIn(b"STAFF ORDER",self.client.get("/order").data)
        csrf=self.staff_login()
        self.assertEqual(self.client.post("/staff/daily/assisted/start").status_code,403)
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}):
            normal=self.form_fields()
            normal["staff_assisted"]="1"
            public=self.client.post("/order",data=normal,follow_redirects=False)
            self.assertEqual(public.status_code,303)
            with app_module.get_db() as con:
                row=con.execute(
                    "SELECT order_source,customer_verification FROM daily_orders WHERE order_ref=?",
                    (public.headers["Location"].rsplit("/",1)[-1],)).fetchone()
                self.assertEqual(tuple(row),("customer","pending"))
            self.assertEqual(self.client.post("/staff/daily/assisted/start",
                data={"csrf_token":csrf}).status_code,303)
            self.assertIn(b"STAFF ORDER",self.client.get("/order").data)
            self.assertEqual(self.client.post("/staff/daily/assisted/stop",
                data={"csrf_token":csrf}).status_code,303)
            self.assertNotIn(b"STAFF ORDER",self.client.get("/order").data)

    def test_staff_assisted_browser_never_authenticates_customer_after_exit(self):
        self.open_menu()
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            self.form_fields()
            csrf=self.staff_login()
            self.client.post("/staff/daily/assisted/start",
                data={"csrf_token":csrf})
            fields=self.form_fields()
            fields["customer_name"]="Resident One"
            fields["customer_mobile"]="9876543211"
            fields["building_flat"]="Tulip 117"
            staff=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(staff.status_code,303)
            self.client.post("/staff/daily/assisted/stop",
                data={"csrf_token":csrf})
            after=self.client.get("/order")
            self.assertNotIn(b"Ordering as",after.data)
            publicfields=self.form_fields()
            publicfields["customer_name"]="Resident One"
            publicfields["customer_mobile"]="9876543211"
            publicfields["building_flat"]="Tulip 117"
            public=self.client.post("/order",data=publicfields,follow_redirects=False)
            self.assertEqual(public.status_code,303)
            ref=public.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                row=con.execute(
                    "SELECT customer_verification,order_source FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
                self.assertEqual(tuple(row),("pending","customer"))

    def test_staff_can_confirm_existing_whatsapp_on_behalf_order(self):
        self.open_menu()
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            fields=self.form_fields()
            placed=self.client.post("/order",data=fields,follow_redirects=False)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                self.assertEqual(con.execute(
                    "SELECT COUNT(*) FROM daily_customer_devices").fetchone()[0],1)
            csrf=self.staff_login()
            page=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"Customer requested via WhatsApp",page.data)
            result=self.client.post("/staff/daily/order/"+ref+"/customer-verification",
                data={"csrf_token":csrf,"action":"verify",
                      "method":"staff_message","confirmed":"yes"},follow_redirects=False)
            self.assertEqual(result.status_code,302)
            with app_module.get_db() as con:
                order=con.execute("""SELECT customer_verification,customer_verified_via,
                    order_source,risk_level FROM daily_orders WHERE order_ref=?""",
                    (ref,)).fetchone()
                self.assertEqual(tuple(order),("verified","staff_message","staff_assisted",""))
                self.assertEqual(con.execute(
                    "SELECT COUNT(*) FROM daily_customer_devices").fetchone()[0],0)
                self.assertEqual(con.execute(
                    "SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],0)
            self.assertEqual(self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":csrf,"status":"preparing",
                      "date":self.service_date}).status_code,302)

    def test_investigated_exact_signature_still_held_even_in_staff_mode(self):
        self.open_menu()
        ua=("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}), \
             patch("daily_orders.send_investigated_activity_alert") as alert:
            csrf=self.staff_login()
            self.client.post("/staff/daily/assisted/start",
                data={"csrf_token":csrf})
            fields=self.form_fields()
            result=self.client.post("/order",data=fields,follow_redirects=False,
                environ_overrides={"REMOTE_ADDR":"183.82.132.102",
                                   "HTTP_USER_AGENT":ua})
            self.assertEqual(result.status_code,303)
            ref=result.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                order=con.execute(
                    "SELECT risk_level,customer_verification,order_source FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
                self.assertEqual(tuple(order),("hold","pending","staff_assisted"))
            alert.assert_called_once()
            self.assertIn(b"YOUR GAME IS OVER",
                          self.client.get(result.headers["Location"]).data)

    def test_investigated_daily_order_sends_one_dedicated_telegram_warning(self):
        self.open_menu()
        ua=("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}), \
             patch("daily_orders.send_investigated_activity_alert") as alert:
            fields=self.form_fields()
            placed=self.client.post("/order",data=fields,follow_redirects=False,
                environ_overrides={"REMOTE_ADDR":"183.82.132.102","HTTP_USER_AGENT":ua})
            self.assertEqual(placed.status_code,303)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            self.assertEqual(alert.call_count,1)
            self.assertEqual(alert.call_args.kwargs["route"],"daily")
            self.assertEqual(alert.call_args.kwargs["order_ref"],ref)
            self.assertEqual(alert.call_args.kwargs["action"],"held")
            self.assertEqual(alert.call_args.kwargs["match_signal"],
                             "Investigated IP and browser combination")
            # Reposting the same nonce is idempotent: no repeated Telegram alert.
            duplicate=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(duplicate.status_code,303)
            self.assertEqual(alert.call_count,1)

    def test_no_dedicated_investigation_alert_for_regular_order(self):
        self.open_menu()
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}), \
             patch("daily_orders.send_investigated_activity_alert") as alert:
            placed=self.client.post("/order",data=self.form_fields(),
                                    follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            alert.assert_not_called()

    def test_subscription_investigation_block_sends_telegram_alert(self):
        self.client.get("/website")
        with self.client.session_transaction() as sess:
            csrf=sess["csrf_token"]
        ua=("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
        data={
            "name":"Genuine Test Resident","phone":"9876543210",
            "tower":"Tower B","flat":"1204","plan_days":5,
            "delivery_slot":"morning",
            "start_date":app_module.next_available_day().isoformat(),
        }
        with patch("app.send_investigated_activity_alert") as alert:
            placed=self.client.post("/api/upi/orders",json=data,
                headers={"X-CSRF-Token":csrf},
                environ_overrides={"REMOTE_ADDR":"183.82.132.102",
                                   "HTTP_USER_AGENT":ua})
            self.assertEqual(placed.status_code,403)
            self.assertTrue(placed.get_json()["security_hold"])
            alert.assert_called_once()
            self.assertEqual(alert.call_args.kwargs["route"],"subscription")
            self.assertEqual(alert.call_args.kwargs["action"],"blocked")
            self.assertEqual(alert.call_args.kwargs["match_signal"],"subscription_match")

    def test_dedicated_telegram_security_message_is_private_and_not_identity_proof(self):
        from telegram_alerts import send_investigated_activity_alert
        with patch.dict(os.environ, {
            "TELEGRAM_BOT_TOKEN":"test-bot-secret",
            "TELEGRAM_CHAT_ID":"-1001234",
        }), patch("telegram_alerts._send_text",return_value=True) as send:
            done=send_investigated_activity_alert(
                route="daily",occurred_at="2026-12-08 11:35:00",
                action="held",order_ref="PFD-TEST-ABC",
                match_signal="Investigated IP and browser combination",
            )
            self.assertTrue(done)
            send.assert_called_once()
            msg=send.call_args.args[2]
            self.assertIn("INVESTIGATED ACTIVITY ALERT",msg)
            self.assertIn("PFD-TEST-ABC",msg)
            self.assertIn("2026-12-08 11:35:00 IST",msg)
            self.assertIn("YOUR GAME IS OVER",msg)
            self.assertIn("not proof of a person's identity",msg)
            self.assertIn("read not independently confirmed",msg)
            self.assertNotIn("test-bot-secret",msg)
            self.assertNotIn("183.82.132.102",msg)


    def test_old_regular_history_is_not_mislabelled_first_order_but_requires_confirmation(self):
        self.open_menu()
        with app_module.get_db() as con:
            con.execute("""INSERT INTO daily_orders (
                order_ref,nonce,created_at,service_date,juice,portions,unit_price,
                total_price,delivery_slot,building_flat,updated_at,name,phone,
                status,customer_verification)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                ("OLD-GENUINE-2026","old-nonce-verified",
                 "2026-11-10T08:10:00+05:30","2026-11-10",
                 "Mosambi",1,99,99,"morning","Tulip - 117",
                 "2026-11-10T08:10:00+05:30","Param",
                 "9619140077","delivered","legacy"))
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}), \
             patch("daily_orders.send_daily_order_alert") as alert:
            fields=self.form_fields()
            fields["customer_name"]="Param"
            fields["customer_mobile"]="9619140077"
            fields["building_flat"]="Tulip 117"
            placed=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            self.assertEqual(alert.call_count,1)
            alerted=alert.call_args.args[0]
            self.assertEqual(alerted["past_delivery_dates"],1)
            self.assertEqual(alerted["past_order_count"],1)
            self.assertEqual(alerted["customer_verification"],"pending")
            with app_module.get_db() as con:
                status=con.execute(
                    "SELECT customer_verification,otp_required FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
                self.assertEqual(tuple(status),("pending",0))
            self.staff_login()
            dashboard=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"PREVIOUS DELIVERIES",dashboard.data)
            self.assertIn(b"CONFIRM ONCE",dashboard.data)
            self.assertIn(b"previously delivered date(s)",dashboard.data)
            rejected=self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":"staff-test-csrf","status":"preparing",
                      "date":self.service_date})
            self.assertEqual(rejected.status_code,409)
            verified=self.client.post("/staff/daily/order/"+ref+"/customer-verification",
                data={"csrf_token":"staff-test-csrf","action":"verify",
                      "method":"resident_directory","confirmed":"yes"})
            self.assertEqual(verified.status_code,302)
            self.assertIn(b"NO FURTHER CALL",self.client.get(
                "/staff?date="+self.service_date).data)
            subsequent=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(subsequent.status_code,303)

    def test_old_regular_history_recomputed_for_already_received_order(self):
        self.open_menu()
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}):
            fields=self.form_fields()
            posted=self.client.post("/order",data=fields,follow_redirects=False)
            self.assertEqual(posted.status_code,303)
            ref=posted.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                con.execute("""INSERT INTO daily_orders (
                    order_ref,nonce,created_at,service_date,juice,portions,unit_price,
                    total_price,delivery_slot,building_flat,updated_at,name,phone,
                    status,customer_verification)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    ("OLD-RECORD-PRIOR","old-nonce-replayed",
                     "2026-11-10T08:10:00+05:30","2026-11-10",
                     "Pineapple",1,99,99,"morning","Tower B-1204",
                     "2026-11-10T08:10:00+05:30","Ananya",
                     "9876543210","delivered","legacy"))
            self.staff_login()
            staff=self.client.get("/staff?date="+self.service_date)
            self.assertEqual(staff.status_code,200)
            self.assertIn(b"PREVIOUS DELIVERIES",staff.data)
            self.assertIn(ref.encode(),staff.data)

    def test_previous_orders_not_delivered_never_auto_verify(self):
        self.open_menu()
        with patch.dict(os.environ,{"PUREFRUIT_ORDER_MODE":"frictionless"}), \
             patch("daily_orders.send_daily_order_alert") as alert:
            first=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(first.status_code,303)
            nextreq=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(nextreq.status_code,303)
            ref=nextreq.headers["Location"].rsplit("/",1)[-1]
            self.assertEqual(alert.call_args.args[0]["past_order_count"],1)
            self.assertEqual(alert.call_args.args[0]["past_delivery_dates"],0)
            with app_module.get_db() as con:
                row=con.execute("SELECT customer_verification FROM daily_orders WHERE order_ref=?",
                                (ref,)).fetchone()
                self.assertEqual(row["customer_verification"],"pending")
            self.staff_login()
            page=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"PREVIOUS ORDER DETAILS",page.data)

    def test_telegram_differentiates_old_delivery_history_without_auto_trust(self):
        from telegram_alerts import send_daily_order_alert
        example={"order_ref":"PFD-TEST-11","delivery_slot":"afternoon",
                 "customer_verification":"pending","risk_level":"",
                 "name":"Customer","phone":"9999999999","juice":"Pineapple",
                 "building_flat":"Tulip 117","portions":1,"total_price":99,
                 "service_date":"2026-12-08",
                 "past_order_count":3,"past_delivery_dates":2}
        with patch.dict(os.environ,{
            "TELEGRAM_BOT_TOKEN":"bot-key-for-tests",
            "TELEGRAM_CHAT_ID":"-100123"}), \
             patch("telegram_alerts._send_text",return_value=True) as sender:
            self.assertTrue(send_daily_order_alert(example))
            textmsg=sender.call_args.args[2]
            self.assertIn("RETURNING DELIVERY DETAILS — CONFIRM ONCE",textmsg)
            self.assertIn("2 previously delivered date(s)",textmsg)
            self.assertIn("do not authenticate this browser",textmsg)
            self.assertNotIn("NO CALL NEEDED",textmsg)

    def test_investigated_ip_and_browser_match_only_goes_on_review_hold(self):
        self.open_menu()
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}):
            fields=self.form_fields()
            ua=("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
                "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
            req=self.client.post("/order",data=fields,follow_redirects=False,
                environ_overrides={"REMOTE_ADDR":"183.82.132.102","HTTP_USER_AGENT":ua})
            self.assertEqual(req.status_code,303)
            ref=req.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                order=con.execute(
                    "SELECT risk_level,customer_verification,risk_reason FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
            self.assertEqual(order["risk_level"],"hold")
            self.assertEqual(order["customer_verification"],"pending")
            self.assertEqual(order["risk_reason"],"Investigated IP and browser combination")
            thanks=self.client.get(req.headers["Location"])
            self.assertIn(b"YOUR GAME IS OVER",thanks.data)
            self.assertIn(b"We will be filing a cyber fraud complaint shortly",thanks.data)
            self.assertNotIn(b"A CYBER COMPLAINT IS ALREADY FILED",thanks.data)
            self.assertNotIn(b"Optional UPI payment",thanks.data)
            self.staff_login()
            staff=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"SECURITY HOLD",staff.data)
            self.assertIn(b"Investigated IP and browser combination",staff.data)
            self.assertEqual(self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":"staff-test-csrf","status":"preparing",
                      "date":self.service_date}).status_code,409)

    def test_same_ip_but_different_browser_not_automatically_flagged(self):
        self.open_menu()
        with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}):
            fields=self.form_fields()
            placed=self.client.post("/order",data=fields,follow_redirects=False,
                environ_overrides={"REMOTE_ADDR":"183.82.132.102",
                                   "HTTP_USER_AGENT":"Another browser on a shared network"})
            self.assertEqual(placed.status_code,303)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                row=con.execute("SELECT risk_level FROM daily_orders WHERE order_ref=?",
                                (ref,)).fetchone()
                self.assertEqual(row["risk_level"],"")

    def test_customer_can_forget_cookie_without_erasing_orders(self):
        self.open_menu()
        fields = self.form_fields()
        self.client.post("/order", data=fields)
        with self.client.session_transaction() as sess:
            token = sess["csrf_token"]
        r = self.client.post("/daily/forget", data={"csrf_token": token})
        self.assertEqual(r.status_code, 303)
        self.assertNotIn(b"Ordering as", self.client.get("/order").data)
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_orders").fetchone()[0], 1)

    def test_1000_orders_per_delivery_date_cap_and_delete(self):
        self.open_menu()
        fields = self.form_fields()
        self.seed_orders(MAX_DAILY_ORDERS)
        blocked = self.client.post("/order", data=fields)
        self.assertEqual(blocked.status_code, 409)
        closed = self.client.get("/order")
        self.assertIn(b"Ordering is currently closed", closed.data)
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_orders").fetchone()[0], 1000)
        csrf = self.staff_login()
        # Real orders cannot be deleted until staff explicitly mark them Test.
        blocked_delete = self.client.post("/staff/daily/order/TEST-0/delete",
            data={"csrf_token": csrf, "confirm_ref": "TEST-0", "date": self.service_date})
        self.assertEqual(blocked_delete.status_code, 302)
        with app_module.get_db() as con:
            self.assertIsNone(con.execute(
                "SELECT deleted_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()[0])
        classified = self.client.post("/staff/daily/order/TEST-0/type",
            data={"csrf_token": csrf, "order_type": "test", "date": self.service_date})
        self.assertEqual(classified.status_code, 302)
        removed = self.client.post("/staff/daily/order/TEST-0/delete",
            data={"csrf_token": csrf, "confirm_ref": "TEST-0", "date": self.service_date})
        self.assertEqual(removed.status_code, 302)
        with app_module.get_db() as con:
            row = con.execute("SELECT deleted_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()
        self.assertIsNotNone(row["deleted_at"])
        self.assertIn(b"Number of portions", self.client.get("/order").data)

    def test_cannot_delete_paid_test_or_actual_preparing_order(self):
        self.seed_orders(2)
        with app_module.get_db() as con:
            con.execute("""UPDATE daily_orders SET order_type='test',
                payment_status='paid', paid_at='2026-11-23T06:00:00' WHERE order_ref='TEST-0'""")
            con.execute("UPDATE daily_orders SET status='preparing' WHERE order_ref='TEST-1'")
        csrf = self.staff_login()
        for ref in ("TEST-0", "TEST-1"):
            r = self.client.post(f"/staff/daily/order/{ref}/delete",
                data={"csrf_token": csrf, "confirm_ref": ref, "date": self.service_date})
            self.assertEqual(r.status_code, 302)
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_orders WHERE deleted_at IS NOT NULL").fetchone()[0], 0)
        # A classified Test may be removed even if preparation was started.
        classified = self.client.post("/staff/daily/order/TEST-1/type",
            data={"csrf_token": csrf, "order_type": "test", "date": self.service_date})
        self.assertEqual(classified.status_code, 302)
        removed = self.client.post("/staff/daily/order/TEST-1/delete",
            data={"csrf_token": csrf, "confirm_ref": "TEST-1", "date": self.service_date})
        self.assertEqual(removed.status_code, 302)
        with app_module.get_db() as con:
            row = con.execute("SELECT order_type,deleted_at FROM daily_orders WHERE order_ref='TEST-1'").fetchone()
            self.assertEqual(row["order_type"], "test")
            self.assertIsNotNone(row["deleted_at"])

    def test_staff_can_mark_order_actual_or_test_and_delete_only_test(self):
        self.open_menu()
        self.seed_orders(1)
        csrf = self.staff_login()
        url = "/staff/daily/order/TEST-0"
        initial = self.client.get("/staff?date=" + self.service_date)
        self.assertIn(b'class="type-badge actual">ACTUAL</span>', initial.data)
        self.assertNotIn(b'<button class="danger" type="submit">Delete test</button>', initial.data)
        # Invalid classification cannot mutate the record.
        self.assertEqual(self.client.post(url + "/type",
            data={"csrf_token": csrf, "order_type": "other"}).status_code, 400)
        marked_test = self.client.post(url + "/type",
            data={"csrf_token": csrf, "order_type": "test", "date": self.service_date})
        self.assertEqual(marked_test.status_code, 302)
        page = self.client.get("/staff?date=" + self.service_date)
        self.assertIn(b'class="type-badge test">TEST</span>', page.data)
        self.assertIn(b'<button class="danger" type="submit">Delete test</button>', page.data)
        back_to_actual = self.client.post(url + "/type",
            data={"csrf_token": csrf, "order_type": "actual", "date": self.service_date})
        self.assertEqual(back_to_actual.status_code, 302)
        with app_module.get_db() as con:
            row = con.execute("SELECT order_type,deleted_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()
            self.assertEqual(row["order_type"], "actual")
            self.assertIsNone(row["deleted_at"])
        forbidden_delete = self.client.post(url + "/delete",
            data={"csrf_token": csrf, "confirm_ref": "TEST-0", "date": self.service_date})
        self.assertEqual(forbidden_delete.status_code, 302)
        with app_module.get_db() as con:
            self.assertIsNone(con.execute("SELECT deleted_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()[0])

    def test_retires_only_four_screenshot_test_refs_and_protects_paid(self):
        self.assertEqual(len(REQUESTED_TEST_CLEANUP_REFS), 4)
        # Create rows resembling the production screenshot, with controlled values.
        # One screenshot test ref has since been marked paid: it must survive.
        refs = list(REQUESTED_TEST_CLEANUP_REFS)
        preserved_paid = "PFD-261123-C78F63B732C5"
        with app_module.get_db() as con:
            for idx, ref in enumerate(refs + [preserved_paid, "UNRELATED-UNPAID-1"]):
                state = "paid" if idx in (2, 4) else ("pending_verification" if idx == 1 else "unpaid")
                paid_at = "2026-11-23T07:00:00" if idx in (2, 4) else None
                con.execute("""INSERT INTO daily_orders
                    (order_ref,nonce,created_at,service_date,juice,portions,unit_price,
                     total_price,delivery_slot,building_flat,updated_at,name,phone,
                     payment_status,paid_at)
                    VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (ref, f"cleanup-nonce-{idx}", "2026-11-23T07:30:00",
                     self.service_date, "Mosambi", 1, 99, 99, "morning",
                     "Tower A / 101", "2026-11-23T07:30:00", "Screenshot Test", "9876543210",
                     state, paid_at))
            changed = retire_screenshot_test_orders(con, "2026-11-23T07:45:00")
        self.assertEqual(changed, 3)
        with app_module.get_db() as con:
            for idx, ref in enumerate(refs):
                row = con.execute(
                    "SELECT deleted_at,order_type,payment_status FROM daily_orders WHERE order_ref=?",
                    (ref,),
                ).fetchone()
                if idx == 2:
                    self.assertIsNone(row["deleted_at"])
                    self.assertEqual(row["payment_status"], "paid")
                    self.assertEqual(row["order_type"], "actual")
                else:
                    self.assertIsNotNone(row["deleted_at"])
                    self.assertEqual(row["order_type"], "test")
            for ref in (preserved_paid, "UNRELATED-UNPAID-1"):
                self.assertIsNone(con.execute(
                    "SELECT deleted_at FROM daily_orders WHERE order_ref=?", (ref,)
                ).fetchone()[0])
            self.assertEqual(retire_screenshot_test_orders(con, "2026-11-23T07:46:00"), 0)
        self.staff_login()
        page = self.client.get("/staff?date=" + self.service_date)
        for idx, ref in enumerate(refs):
            if idx != 2:
                self.assertNotIn(ref.encode(), page.data)
        self.assertIn(preserved_paid.encode(), page.data)

    def test_archive_old_orders_preserves_paid_history_and_restore(self):
        self.seed_orders(2)
        prior = (app_module.now_ist().date() - timedelta(days=1)).isoformat()
        with app_module.get_db() as con:
            con.execute("UPDATE daily_orders SET service_date=?,payment_status='paid',payment_method='upi',paid_at=? WHERE order_ref='TEST-0'",
                        (prior, "2026-11-20T12:00:00"))
        csrf = self.staff_login()
        no_confirm = self.client.post("/staff/daily/archive-old", data={"csrf_token": csrf})
        self.assertEqual(no_confirm.status_code, 400)
        archived = self.client.post("/staff/daily/archive-old",
            data={"csrf_token": csrf, "confirm_archive": "yes"})
        self.assertEqual(archived.status_code, 302)
        with app_module.get_db() as con:
            prior_row = con.execute("SELECT archived_at,payment_status,paid_at,deleted_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()
            current_row = con.execute("SELECT archived_at FROM daily_orders WHERE order_ref='TEST-1'").fetchone()
        self.assertIsNotNone(prior_row["archived_at"])
        self.assertEqual(prior_row["payment_status"], "paid")
        self.assertIsNotNone(prior_row["paid_at"])
        self.assertIsNone(prior_row["deleted_at"])
        self.assertIsNone(current_row["archived_at"])
        self.assertIn(b"TEST-0", self.client.get("/staff?view=archived").data)
        self.assertNotIn(b"TEST-0", self.client.get("/staff?date="+prior).data)
        restored = self.client.post("/staff/daily/order/TEST-0/restore",
            data={"csrf_token": csrf, "date": prior})
        self.assertEqual(restored.status_code, 302)
        with app_module.get_db() as con:
            self.assertIsNone(con.execute("SELECT archived_at FROM daily_orders WHERE order_ref='TEST-0'").fetchone()[0])

    def test_no_payment_app_buttons_and_manual_fallback(self):
        self.open_menu()
        order = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
        self.assertEqual(order.status_code, 303)
        self.assertEqual(app_module.UPI_PAYEE_ADDRESS, "9619140077-huf@ybl")
        self.assertEqual(app_module.UPI_PAYEE_NAME, "PARAMPRAKASH RAJENDRA MANDLOI KARTA")
        page = self.client.get(order.headers["Location"])
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"9619140077-huf@ybl", page.data)
        self.assertIn(b"Copy UPI ID", page.data)
        self.assertIn(b"Pay to UPI ID", page.data)
        self.assertIn(b"Open QR image to save", page.data)
        self.assertIn(b"Order request received", page.data)
        self.assertIn(b"I've made payment", page.data)
        # The customer requested no PhonePe or Google Pay buttons.
        self.assertNotIn(b'id="upi-phonepe"', page.data)
        self.assertNotIn(b'id="upi-gpay"', page.data)
        self.assertIn(b"Recommended: Pay to mobile number", page.data)
        self.assertIn(b"9619140077", page.data)
        self.assertIn(b"Copy number", page.data)
        self.assertIn(b"QR amount: ", page.data)
        self.assertNotIn(b"phonepe://pay?", page.data)
        self.assertNotIn(b"tez://upi/pay?", page.data)
        self.assertNotIn(b'href="upi://pay?', page.data)
        self.assertNotIn(b"wa.me/", page.data)
        ref = order.headers["Location"].rsplit("/", 1)[-1]
        qr = self.client.get("/daily/qr/"+ref+".png")
        self.assertEqual(qr.status_code, 200)
        self.assertEqual(qr.content_type, "image/png")
        self.assertGreater(len(qr.data), 100)
        uri = build_order_qr_uri(
            app_module.UPI_PAYEE_ADDRESS, app_module.UPI_PAYEE_NAME,
            {"total_price": 297, "order_ref": ref},
        )
        self.assertIn("am=297.00", uri)
        self.assertIn("pa=9619140077-huf%40ybl", uri)
        self.assertIn("cu=INR", uri)

    def test_amount_matches_portions_in_db_page_and_qr(self):
        self.open_menu()
        for qty in (1, 2, 5, 10):
            with self.subTest(qty=qty):
                # A distinct customer browser for each independent order.
                self.client = app.test_client()
                fields = self.form_fields()
                fields["portions"] = str(qty)
                response = self.client.post("/order", data=fields, follow_redirects=False)
                self.assertEqual(response.status_code, 303)
                ref = response.headers["Location"].rsplit("/", 1)[-1]
                with app_module.get_db() as con:
                    row = con.execute(
                        "SELECT portions,unit_price,total_price FROM daily_orders WHERE order_ref=?",
                        (ref,)
                    ).fetchone()
                self.assertEqual(row["portions"], qty)
                self.assertEqual(row["unit_price"], 99)
                self.assertEqual(row["total_price"], qty * 99)
                page = self.client.get(response.headers["Location"])
                self.assertIn(f"Total ({qty} × ₹99)".encode("utf-8"), page.data)
                self.assertIn(f'₹{qty*99}'.encode("utf-8"), page.data)
                self.assertIn(f'id="upi-amount">{qty*99}</span>'.encode("utf-8"), page.data)
                qr = build_order_qr_uri(
                    app_module.UPI_PAYEE_ADDRESS, app_module.UPI_PAYEE_NAME,
                    {"total_price": row["total_price"], "order_ref": ref},
                )
                self.assertIn(f"am={qty*99:.2f}", qr)
                phonepe = build_phonepe_payment_uri(
                    app_module.UPI_PAYEE_ADDRESS, app_module.UPI_PAYEE_NAME,
                    {"total_price": row["total_price"], "order_ref": ref},
                )
                self.assertIn(f"am={qty*99:.2f}", phonepe)
                self.assertIn("pa=9619140077-huf%40ybl", phonepe)
                self.assertNotIn("tr=", phonepe)
                self.assertNotIn("mode=", phonepe)
                self.assertNotIn(b"phonepe://pay?", page.data)

    def test_limit_is_1000_orders_and_10_portions(self):
        self.assertEqual(MAX_DAILY_ORDERS, 1000)
        self.open_menu()
        form = self.client.get("/order")
        self.assertIn(b'max="10"', form.data)
        self.assertIn(b"Maximum 10 portions per order", form.data)
        self.assertIn(b"Math.min(10,", form.data)
        for invalid in ("0", "11", "30", "100"):
            fields = self.form_fields()
            fields["portions"] = invalid
            response = self.client.post("/order", data=fields)
            self.assertEqual(response.status_code, 400)
        fields = self.form_fields()
        fields["portions"] = "10"
        response = self.client.post("/order", data=fields, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        ref = response.headers["Location"].rsplit("/", 1)[-1]
        with app_module.get_db() as con:
            row = con.execute("SELECT portions,total_price FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
            self.assertEqual(row["portions"], 10)
            self.assertEqual(row["total_price"], 990)

    def test_amount_respects_price_saved_at_order_time(self):
        self.open_menu()
        with app_module.get_db() as con:
            con.execute(
                "UPDATE daily_menus SET unit_price=115,updated_at='price-v2' WHERE service_date=?",
                (self.service_date,),
            )
        fields = self.form_fields()
        fields["portions"] = "4"
        response = self.client.post("/order", data=fields, follow_redirects=False)
        self.assertEqual(response.status_code, 303)
        ref = response.headers["Location"].rsplit("/", 1)[-1]
        with app_module.get_db() as con:
            row = con.execute(
                "SELECT portions,unit_price,total_price FROM daily_orders WHERE order_ref=?",
                (ref,),
            ).fetchone()
        self.assertEqual(row["total_price"], 460)
        self.assertEqual(row["unit_price"], 115)
        page = self.client.get(response.headers["Location"])
        self.assertIn("Total (4 × ₹115)".encode("utf-8"), page.data)
        self.assertIn(b'id="upi-amount">460</span>', page.data)
        uri = build_order_qr_uri(
            app_module.UPI_PAYEE_ADDRESS, app_module.UPI_PAYEE_NAME,
            {"total_price": row["total_price"], "order_ref": ref},
        )
        self.assertIn("am=460.00", uri)
        # Changing today's menu after booking must not alter amount due.
        with app_module.get_db() as con:
            con.execute(
                "UPDATE daily_menus SET unit_price=99,updated_at='price-v3' WHERE service_date=?",
                (self.service_date,),
            )
        self.assertIn(b'id="upi-amount">460</span>',
                      self.client.get(response.headers["Location"]).data)

    def test_order_page_is_compact_with_persistent_checkout_and_large_slots(self):
        self.open_menu()
        page = self.client.get("/order")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"aspect-ratio:2/1", page.data)
        self.assertIn(b"object-fit:contain", page.data)
        self.assertIn(b"purefruit-five-bottles.webp", page.data)
        self.assertNotIn(b"selected.dataset.image", page.data)
        self.assertIn(b"font-size:18px", page.data)
        self.assertIn(b"class=\"slot-time\"", page.data)
        self.assertIn(b"position:fixed", page.data)
        self.assertIn(b'class="checkout-dock"', page.data)
        self.assertIn(b'id="submit" type="submit">Place Order', page.data)
        self.assertIn(b"Number of portions", page.data)
        self.assertNotIn(b"trial-banner", page.data)
        self.assertIn(b'maxlength="32"', page.data)
        self.assertIn(b"normalizeIndianPhone", page.data)
        self.assertIn(b"clipboardData", page.data)

    def test_payment_made_reports_only_and_does_not_hold_delivery(self):
        self.open_menu()
        placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
        self.assertEqual(placed.status_code, 303)
        ref = placed.headers["Location"].rsplit("/", 1)[-1]
        with self.client.session_transaction() as sess:
            csrf = sess["csrf_token"]
        path = "/daily/thanks/" + ref + "/payment-made"
        reported = self.client.post(path, data={"csrf_token": csrf}, follow_redirects=False)
        self.assertEqual(reported.status_code, 303)
        with app_module.get_db() as con:
            row = con.execute(
                "SELECT payment_status,payment_reported_at,paid_at,status FROM daily_orders WHERE order_ref=?",
                (ref,)).fetchone()
        self.assertEqual(row["payment_status"], "pending_verification")
        self.assertIsNotNone(row["payment_reported_at"])
        self.assertIsNone(row["paid_at"])
        self.assertEqual(row["status"], "new")
        thanks = self.client.get(reported.headers["Location"])
        self.assertIn(b"Payment reported", thanks.data)
        self.assertIn(b"Customer confirmation is a separate requirement", thanks.data)
        self.assertNotIn(b"wa.me/", thanks.data)
        # Repeated tapping is safe.
        self.assertEqual(self.client.post(path, data={"csrf_token": csrf}).status_code, 303)
        with app_module.get_db() as con:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM daily_orders WHERE payment_status='pending_verification'"
            ).fetchone()[0], 1)
        # Staff alone can verify actual payment; customer click cannot.
        staff_csrf = self.staff_login()
        confirmed = self.client.post("/staff/daily/order/"+ref+"/paid",
            data={"csrf_token": staff_csrf, "verified": "yes",
                  "payment_method": "upi", "date": self.service_date})
        self.assertEqual(confirmed.status_code, 302)
        with app_module.get_db() as con:
            paid = con.execute("SELECT payment_status,paid_at FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
        self.assertEqual(paid["payment_status"], "paid")
        self.assertIsNotNone(paid["paid_at"])

    def test_payment_report_requires_same_browser_and_csrf(self):
        self.open_menu()
        placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
        ref = placed.headers["Location"].rsplit("/", 1)[-1]
        path = "/daily/thanks/" + ref + "/payment-made"
        without_csrf = self.client.post(path)
        self.assertEqual(without_csrf.status_code, 403)
        other_browser = app.test_client()
        other_browser.get("/order")
        with other_browser.session_transaction() as sess:
            other_csrf = sess["csrf_token"]
        rejected = other_browser.post(path, data={"csrf_token": other_csrf})
        self.assertEqual(rejected.status_code, 403)

    def test_unverified_order_cannot_be_dispatched_until_staff_confirms(self):
        self.open_menu()
        posted = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
        self.assertEqual(posted.status_code, 303)
        ref = posted.headers["Location"].split("/")[-1]
        order_url = "/staff/daily/order/" + ref
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT customer_verification FROM daily_orders").fetchone()[0],
                             "pending")
        # Public customers and unverified orders cannot approve themselves.
        forbidden = self.client.post(order_url + "/customer-verification",
                                     data={"action": "verify", "method": "phone_call", "confirmed": "yes"})
        self.assertEqual(forbidden.status_code, 302)
        csrf = self.staff_login()
        for next_state in ("preparing", "delivered"):
            blocked = self.client.post(order_url + "/status", data={
                "csrf_token": csrf, "status": next_state, "date": self.service_date,
            })
            self.assertEqual(blocked.status_code, 409)
        missing_evidence = self.client.post(order_url + "/customer-verification", data={
            "csrf_token": csrf, "action": "verify", "method": "phone_call",
        })
        self.assertEqual(missing_evidence.status_code, 400)
        confirmed = self.client.post(order_url + "/customer-verification", data={
            "csrf_token": csrf, "action": "verify", "method": "phone_call",
            "confirmed": "yes",
        })
        self.assertEqual(confirmed.status_code, 302)
        with app_module.get_db() as con:
            row = con.execute("SELECT customer_verification,customer_verified_via FROM daily_orders").fetchone()
        self.assertEqual((row["customer_verification"], row["customer_verified_via"]),
                         ("verified", "phone_call"))
        for next_state in ("preparing", "delivered"):
            allowed = self.client.post(order_url + "/status", data={
                "csrf_token": csrf, "status": next_state, "date": self.service_date,
            })
            self.assertEqual(allowed.status_code, 302)
        self.assertIn(b"Delivery confirmed", self.client.get(posted.headers["Location"]).data)

    def test_sms_otp_confirms_order_only_after_provider_checks_code(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "fake-in-tests-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as send, patch("daily_orders.requests.get") as verify:
            send.return_value.status_code = 200
            send.return_value.json.return_value = {"type": "success"}
            verify.return_value.status_code = 200
            verify.return_value.json.return_value = {"type": "success"}
            placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(placed.status_code, 303)
            self.assertEqual(send.call_count, 1)
            params = send.call_args.kwargs["params"]
            self.assertEqual(params["mobile"], "919876543210")
            self.assertEqual(params["otp_length"], "6")
            self.assertEqual(params["otp_expiry"], "5")
            ref = placed.headers["Location"].split("/")[-1]
            thankyou = self.client.get(placed.headers["Location"])
            self.assertIn(b"Confirm your first order with an SMS code", thankyou.data)
            self.assertIn(b"ending in <strong>3210</strong>", thankyou.data)
            self.assertIn(b"Verify &amp; confirm order", thankyou.data)
            self.assertNotIn(b"wa.me/", thankyou.data)
            self.assertNotIn(b"Optional UPI payment", thankyou.data)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            staff_csrf = self.staff_login()
            prohibited = self.client.post("/staff/daily/order/"+ref+"/customer-verification",
                data={"csrf_token":staff_csrf, "action":"verify", "method":"phone_call", "confirmed":"yes"})
            self.assertEqual(prohibited.status_code, 409)
            blocked = self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":staff_csrf, "status":"delivered"})
            self.assertEqual(blocked.status_code, 409)
            with app_module.get_db() as con:
                self.assertEqual(con.execute(
                    "SELECT customer_verification,otp_required FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()[:], ("pending", 1))
            confirmed = self.client.post("/daily/thanks/"+ref+"/verify-otp",
                data={"csrf_token":staff_csrf,"otp":"123456"}, follow_redirects=False)
            self.assertEqual(confirmed.status_code, 303)
            self.assertEqual(verify.call_args.kwargs["params"],
                             {"mobile":"919876543210","otp":"123456"})
            with app_module.get_db() as con:
                row = con.execute(
                    "SELECT customer_verification,customer_verified_via FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
                self.assertEqual(tuple(row), ("verified","sms_otp"))
            after = self.client.get("/daily/thanks/"+ref)
            self.assertIn(b"Delivery confirmed", after.data)
            self.assertIn(b"Optional UPI payment", after.data)
            allowed = self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":staff_csrf, "status":"delivered"})
            self.assertEqual(allowed.status_code, 302)

    def test_sms_otp_wrong_code_limited_and_no_cross_browser_verification(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "fake-in-tests-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as send, patch("daily_orders.requests.get") as verify:
            send.return_value.status_code = 200
            send.return_value.json.return_value = {"type":"success"}
            verify.return_value.status_code = 200
            verify.return_value.json.return_value = {"type":"error"}
            placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = placed.headers["Location"].split("/")[-1]
            other = app.test_client()
            other.get("/order")
            with other.session_transaction() as sess:
                other_csrf = sess["csrf_token"]
            self.assertEqual(other.post("/daily/thanks/"+ref+"/verify-otp",
                data={"csrf_token":other_csrf,"otp":"111111"}).status_code,403)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            for _ in range(5):
                bad = self.client.post("/daily/thanks/"+ref+"/verify-otp",
                    data={"csrf_token":csrf,"otp":"111111"})
                self.assertEqual(bad.status_code, 303)
            self.assertEqual(verify.call_count, 5)
            locked = self.client.post("/daily/thanks/"+ref+"/verify-otp",
                data={"csrf_token":csrf,"otp":"111111"})
            self.assertEqual(locked.status_code, 429)
            self.assertEqual(self.client.post("/daily/thanks/"+ref+"/resend-otp",
                data={"csrf_token":csrf}).status_code, 303)
            self.assertEqual(send.call_count,1)  # 60-second cooldown




    def test_failed_sms_without_diagnostic_does_not_claim_provider_response(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-auth",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "test-token",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "error", "message": "Unexpected failure"
            }
            sent = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = sent.headers["Location"].rsplit("/",1)[-1]
            # Model an error record written before safe error categorisation existed.
            with app_module.get_db() as con:
                con.execute("UPDATE daily_orders SET otp_send_error='' WHERE order_ref=?", (ref,))
            self.staff_login()
            page = self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"No detailed error recorded", page.data)
            self.assertIn(b"API: MSG91 Widget", page.data)
            self.assertIn(b"OTP diagnostics: 2026-12-08.3-legacy-customer-history",page.data)
            self.assertNotIn(b"SMS not sent: Provider error", page.data)
            self.assertNotIn(b"test-token", page.data)

    def test_first_order_explains_otp_and_non_active_provider_to_customers(self):
        self.open_menu()
        not_ready = self.client.get("/order")
        self.assertIn(b"No OTP or advance payment needed", not_ready.data)
        self.assertIn(b"We may call to confirm your order", not_ready.data)
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-authkey",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "test-token",
        }):
            ready = self.client.get("/order")
            self.assertIn(b"Legacy SMS verification is enabled for testing", ready.data)
            self.assertIn(b"Payment is optional", ready.data)

    def test_sms_otp_input_always_visible_when_requested_and_autofill_progressive(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-authkey",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "test-token",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "success", "message": "req1234abc5678"
            }
            placed = self.client.post("/order", data=self.form_fields(),
                                      follow_redirects=False)
            self.assertEqual(placed.status_code, 303)
            page = self.client.get(placed.headers["Location"])
            self.assertEqual(page.status_code, 200)
            self.assertIn(b"Confirm your first order with an SMS code", page.data)
            self.assertIn(b"One-time verification on this phone/browser", page.data)
            self.assertIn(b'id="sms-otp-form"', page.data)
            self.assertIn(b'id="otp"', page.data)
            self.assertIn(b'autocomplete="one-time-code"', page.data)
            self.assertIn(b'inputmode="numeric"', page.data)
            self.assertIn(b"OTPCredential", page.data)
            self.assertIn(b"navigator.credentials.get", page.data)
            self.assertIn(b"form.requestSubmit()", page.data)
            self.assertIn(b"MSG91 accepted the SMS request", page.data)

    def test_provider_unknown_safe_plaintext_reason_on_staff_screen(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "private-api-key",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "error", "message": "SMS service unavailable"
            }
            placed = self.client.post("/order", data=self.form_fields(),
                                      follow_redirects=False)
            ref = placed.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                reason = con.execute("SELECT otp_send_error FROM daily_orders WHERE order_ref=?",
                                     (ref,)).fetchone()["otp_send_error"]
            self.assertEqual(reason, "Provider rejected SMS request: SMS service unavailable")
            self.staff_login()
            page = self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"SMS service unavailable", page.data)
            self.assertNotIn(b"private-api-key", page.data)

    def test_provider_partial_error_redacts_unknown_words_and_numbers(self):
        self.open_menu()
        config={
            "MSG91_AUTH_KEY":"private-test-auth-key",
            "MSG91_WIDGET_ID":"test-widget-id",
            "MSG91_WIDGET_TOKEN_AUTH":"",
        }
        with patch.dict(os.environ,config), patch("daily_orders.requests.post") as api:
            api.return_value.status_code=200
            api.return_value.json.return_value={
                "type":"error",
                "message":"Please contact support with ticket 919999999999"
            }
            placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                row=con.execute(
                    "SELECT otp_send_error,customer_verification FROM daily_orders WHERE order_ref=?",
                    (ref,)).fetchone()
            reason=row["otp_send_error"]
            self.assertEqual(
                reason,
                "Provider rejected SMS request: Please contact support with [redacted]"
            )
            self.assertEqual(row["customer_verification"],"pending")
            self.staff_login()
            staff=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"Please contact support with [redacted]",staff.data)
            self.assertNotIn(b"919999999999",staff.data)
            self.assertNotIn(b"private-test-auth-key",staff.data)

    def test_provider_unknown_sensitive_error_is_redacted(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "private-api-key",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "error", "message": "Unrecognized value 919999999999 or secret-abcxyz0123456789"
            }
            placed = self.client.post("/order", data=self.form_fields(),
                                      follow_redirects=False)
            ref = placed.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                reason = con.execute("SELECT otp_send_error FROM daily_orders WHERE order_ref=?",
                                     (ref,)).fetchone()["otp_send_error"]
            self.assertIn("Provider rejected SMS request (type error;", reason)
            self.assertNotIn("919999999999", reason)
            self.assertNotIn("abcxyz", reason)

    def test_provider_malformed_success_does_not_confirm_order(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "private-api-key",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "success", "message": {"reqId": "abcdef01234567"}
            }
            placed = self.client.post("/order", data=self.form_fields(),
                                      follow_redirects=False)
            ref = placed.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                row = con.execute("SELECT otp_send_state,otp_send_error,customer_verification "
                                  "FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
            self.assertEqual(tuple(row),
                ("failed", "MSG91 returned success without a usable OTP request ID", "pending"))

    def test_msg91_widget_captcha_api_failure_is_explained_privately(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-auth",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "test-token",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "error", "message": "Invalid Captcha Token"
            }
            placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = placed.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                order = con.execute(
                    "SELECT otp_send_state,otp_send_error,customer_verification "
                    "FROM daily_orders WHERE order_ref=?", (ref,)
                ).fetchone()
            self.assertEqual(tuple(order), (
                "failed", "Widget CAPTCHA is enabled — server API incompatible",
                "pending"))
            self.staff_login()
            staff = self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"server API incompatible", staff.data)
            self.assertNotIn(b"test-token", staff.data)

    def test_sms_otp_failed_send_has_visible_disabled_input_and_safe_staff_reason(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-authkey",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "test-token",
        }), patch("daily_orders.requests.post") as api:
            api.return_value.status_code = 200
            api.return_value.json.return_value = {
                "type": "error", "message": "Invalid Widget ID"
            }
            placed = self.client.post("/order", data=self.form_fields(),
                                      follow_redirects=False)
            self.assertEqual(placed.status_code, 303)
            page = self.client.get(placed.headers["Location"])
            self.assertIn(b"SMS not sent", page.data)
            self.assertIn(b'id="otp"', page.data)
            self.assertIn(b"disabled", page.data)
            self.assertIn(b"Resend SMS code", page.data)
            ref = placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                order = con.execute(
                    "SELECT otp_send_error,otp_send_state,customer_verification "
                    "FROM daily_orders WHERE order_ref=?", (ref,)
                ).fetchone()
            self.assertEqual(tuple(order),("Widget ID rejected","failed","pending"))
            self.staff_login()
            staff = self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"Legacy SMS failures", staff.data)
            self.assertIn(b"Widget ID rejected", staff.data)
            self.assertIn(b"SMS not sent", staff.data)
            self.assertNotIn(b"test-token", staff.data)

    def test_msg91_widget_verifies_token_and_exact_order_mobile(self):
        self.open_menu()
        config = {
            "MSG91_AUTH_KEY": "test-account-authkey",
            "MSG91_WIDGET_ID": "366c676e5774383036383932",
            "MSG91_WIDGET_TOKEN_AUTH": "test-widget-token",
        }
        jwt = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ0ZXN0IjoidHJ1ZSJ9.fake-signature"
        def provider(status, value):
            class Response:
                status_code = status
                def json(self):
                    return value
            return Response()
        with patch.dict(os.environ, config), patch("daily_orders.requests.post") as api:
            api.side_effect = [
                provider(200, {"type":"success","message":"abc12345fedcba98"}),
                provider(200, {"type":"success","message":jwt}),
                provider(200, {"type":"success","message":"919876543210"}),
            ]
            placed = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            ref = placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                order = con.execute("SELECT otp_provider,otp_widget_req_id,customer_verification "
                                    "FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
            self.assertEqual(tuple(order), ("widget","abc12345fedcba98","pending"))
            self.assertEqual(api.call_count,1)
            send = api.call_args_list[0]
            self.assertTrue(send.args[0].endswith("/widget/sendOtp"))
            self.assertEqual(send.kwargs["json"]["identifier"],"919876543210")
            self.assertEqual(send.kwargs["headers"]["authkey"], "test-account-authkey")
            self.assertNotIn("tokenAuth", send.kwargs["json"])
            self.assertNotIn("tokenAuth", send.kwargs["headers"])
            self.assertNotIn(b"test-widget-token", self.client.get(placed.headers["Location"]).data)
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            confirmed = self.client.post("/daily/thanks/"+ref+"/verify-otp",
                                         data={"csrf_token":csrf,"otp":"123456"})
            self.assertEqual(confirmed.status_code,303)
            self.assertEqual(api.call_count,3)
            verify = api.call_args_list[1]
            self.assertTrue(verify.args[0].endswith("/widget/verifyOtp"))
            self.assertEqual(verify.kwargs["json"]["reqId"],"abc12345fedcba98")
            self.assertEqual(verify.kwargs["headers"]["authkey"],"test-account-authkey")
            self.assertNotIn("tokenAuth",verify.kwargs["json"])
            token_check = api.call_args_list[2]
            self.assertTrue(token_check.args[0].endswith("/widget/verifyAccessToken"))
            self.assertEqual(token_check.kwargs["headers"]["authkey"], "test-account-authkey")
            self.assertEqual(token_check.kwargs["json"]["access-token"],jwt)
            with app_module.get_db() as con:
                verified = con.execute("SELECT customer_verification,customer_verified_via "
                    "FROM daily_orders WHERE order_ref=?", (ref,)).fetchone()
            self.assertEqual(tuple(verified), ("verified","sms_otp"))
            self.assertIn(b"Delivery confirmed", self.client.get(placed.headers["Location"]).data)
            # A previously verified browser can make another order without SMS.
            reordered = self.client.post("/order", data=self.form_fields(),follow_redirects=False)
            self.assertEqual(reordered.status_code,303)
            self.assertEqual(api.call_count,3)
            ref2 = reordered.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                trusted = con.execute("SELECT customer_verification,otp_required FROM daily_orders "
                    "WHERE order_ref=?", (ref2,)).fetchone()
            self.assertEqual(tuple(trusted), ("verified",0))


    def test_widget_server_authkey_works_without_client_widget_token(self):
        self.open_menu()
        config = {
            "MSG91_AUTH_KEY": "server-auth-key",
            "MSG91_WIDGET_ID": "widget-id",
            "MSG91_WIDGET_TOKEN_AUTH": "",
        }
        with patch.dict(os.environ, config), patch("daily_orders.requests.post") as api:
            api.return_value.status_code=200
            api.return_value.json.return_value={
                "type":"success","message":"abcdef1234567890"
            }
            self.assertIn(b"Legacy SMS verification is enabled for testing",self.client.get("/order").data)
            placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            self.assertEqual(api.call_count,1)
            kwargs=api.call_args.kwargs
            self.assertEqual(kwargs["headers"]["authkey"],"server-auth-key")
            self.assertNotIn("tokenAuth",kwargs["json"])
            order_ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                order=con.execute("SELECT otp_provider,otp_send_state FROM daily_orders WHERE order_ref=?",
                                  (order_ref,)).fetchone()
                self.assertEqual(tuple(order),("widget","sent"))

    def test_provider_numeric_error_code_is_safe_staff_diagnostic(self):
        self.open_menu()
        config={
            "MSG91_AUTH_KEY":"test-auth-key",
            "MSG91_WIDGET_ID":"test-widget-id",
            "MSG91_WIDGET_TOKEN_AUTH":"",
        }
        with patch.dict(os.environ,config),patch("daily_orders.requests.post") as api:
            api.return_value.status_code=200
            api.return_value.json.return_value={
                "type":"error","code":201,
                "message":"An unspecified rejection that should not be shown to staff",
            }
            placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                o=con.execute("SELECT otp_send_error FROM daily_orders WHERE order_ref=?",(ref,)).fetchone()
                self.assertEqual(o["otp_send_error"],"Provider rejected SMS request (code 201)")
            self.staff_login()
            page=self.client.get("/staff?date="+self.service_date)
            self.assertIn(b"code 201",page.data)
            self.assertNotIn(b"An unspecified rejection",page.data)
            self.assertNotIn(b"test-auth-key",page.data)

    def test_msg91_widget_rejects_valid_otp_for_someone_elses_number(self):
        self.open_menu()
        config = {
            "MSG91_AUTH_KEY": "test-account-authkey",
            "MSG91_WIDGET_ID": "366c676e5774383036383932",
            "MSG91_WIDGET_TOKEN_AUTH": "test-widget-token",
        }
        jwt = "eyJ0eXAiOiJKV1QiLCJhbGciOiJIUzI1NiJ9.eyJ0ZXN0IjoidHJ1ZSJ9.fake-signature"
        class Reply:
            status_code = 200
            def __init__(self, payload):
                self.payload = payload
            def json(self):
                return self.payload
        with patch.dict(os.environ,config),patch("daily_orders.requests.post") as api:
            api.side_effect = [
                Reply({"type":"success","message":"reqid23456789abc"}),
                Reply({"type":"success","message":jwt}),
                Reply({"type":"success","message":"919999999999"}),
            ]
            placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with self.client.session_transaction() as sess:
                csrf=sess["csrf_token"]
            denied=self.client.post("/daily/thanks/"+ref+"/verify-otp",
                                    data={"csrf_token":csrf,"otp":"123456"})
            self.assertEqual(denied.status_code,303)
            with app_module.get_db() as con:
                check=con.execute("SELECT customer_verification FROM daily_orders WHERE order_ref=?",
                                  (ref,)).fetchone()
                self.assertEqual(check["customer_verification"],"pending")
                self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],0)
            self.staff_login()
            self.assertEqual(self.client.post("/staff/daily/order/"+ref+"/status",
                data={"csrf_token":"staff-test-csrf","status":"delivered"}).status_code,409)

    def test_msg91_widget_fail_closed_if_provider_error_or_unconfigured(self):
        self.open_menu()
        config = {
            "MSG91_AUTH_KEY": "test-account-authkey",
            "MSG91_WIDGET_ID": "366c676e5774383036383932",
            "MSG91_WIDGET_TOKEN_AUTH": "test-widget-token",
        }
        with patch.dict(os.environ,config),patch("daily_orders.requests.post") as api:
            api.return_value.status_code=200
            api.return_value.json.return_value={"type":"error","message":"Invalid Widget ID"}
            placed=self.client.post("/order",data=self.form_fields(),follow_redirects=False)
            self.assertEqual(placed.status_code,303)
            ref=placed.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                check=con.execute("SELECT otp_send_state,customer_verification FROM daily_orders "
                                  "WHERE order_ref=?", (ref,)).fetchone()
            self.assertEqual(tuple(check),("failed","pending"))
            self.assertIn(b"SMS not sent",self.client.get(placed.headers["Location"]).data)
            with self.client.session_transaction() as sess:
                csrf=sess["csrf_token"]
            cannot_confirm=self.client.post("/daily/thanks/"+ref+"/verify-otp",
                data={"csrf_token":csrf,"otp":"123456"})
            self.assertEqual(cannot_confirm.status_code,409)
            self.assertEqual(api.call_count,1)

    def test_otp_verified_browser_can_reorder_without_another_sms(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as sms, patch("daily_orders.requests.get") as verification:
            sms.return_value.status_code = 200
            sms.return_value.json.return_value = {"type":"success"}
            verification.return_value.status_code = 200
            verification.return_value.json.return_value = {"type":"success"}

            first = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(first.status_code, 303)
            ref = first.headers["Location"].rsplit("/", 1)[-1]
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            verified = self.client.post(
                "/daily/thanks/" + ref + "/verify-otp",
                data={"csrf_token":csrf, "otp":"123456"})
            self.assertEqual(verified.status_code, 303)
            self.assertEqual(sms.call_count, 1)
            with app_module.get_db() as con:
                trust = con.execute(
                    "SELECT device_hash, phone, display_name, display_flat, expires_at FROM daily_verified_devices"
                ).fetchone()
            self.assertEqual(trust["phone"], "9876543210")
            self.assertEqual(trust["display_flat"], "Tower B / 1204")

            page = self.client.get("/order")
            self.assertIn(b"Ordering as", page.data)
            self.assertIn(b'value="Tower B / 1204"', page.data)
            second = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(second.status_code, 303)
            self.assertEqual(sms.call_count, 1)  # No repeated OTP.
            second_ref = second.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                row = con.execute(
                    "SELECT otp_required,customer_verification,customer_verified_via "
                    "FROM daily_orders WHERE order_ref=?", (second_ref,)
                ).fetchone()
                audit = con.execute(
                    "SELECT action FROM daily_order_verification_audit "
                    "WHERE order_ref=? AND method='trusted_device'", (second_ref,)
                ).fetchone()
            self.assertEqual(tuple(row), (0, "verified", "trusted_device"))
            self.assertEqual(audit["action"], "verify")
            thanks = self.client.get(second.headers["Location"])
            self.assertIn(b"previously confirmed browser", thanks.data)
            self.assertNotIn(b"Confirm your first order with an SMS code", thanks.data)

    def test_change_of_verified_flat_requires_new_otp(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as sms, patch("daily_orders.requests.get") as verify:
            sms.return_value.status_code = 200
            sms.return_value.json.return_value = {"type": "success"}
            verify.return_value.status_code = 200
            verify.return_value.json.return_value = {"type": "success"}
            first = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = first.headers["Location"].rsplit("/", 1)[-1]
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            self.client.post("/daily/thanks/"+ref+"/verify-otp",
                             data={"csrf_token":csrf, "otp":"123456"})
            changed = self.form_fields()
            changed["building_flat"] = "Lilac / 127"
            submitted = self.client.post("/order", data=changed, follow_redirects=False)
            self.assertEqual(submitted.status_code, 303)
            self.assertEqual(sms.call_count, 2)
            new_ref = submitted.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                result = con.execute(
                    "SELECT otp_required,customer_verification FROM daily_orders WHERE order_ref=?",
                    (new_ref,)).fetchone()
            self.assertEqual(tuple(result), (1, "pending"))

    def test_trust_requires_original_browser_and_expires_and_can_be_forgotten(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as sms, patch("daily_orders.requests.get") as verify:
            sms.return_value.status_code = 200
            sms.return_value.json.return_value = {"type": "success"}
            verify.return_value.status_code = 200
            verify.return_value.json.return_value = {"type": "success"}
            first = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = first.headers["Location"].rsplit("/", 1)[-1]
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            self.client.post("/daily/thanks/"+ref+"/verify-otp",
                             data={"csrf_token":csrf, "otp":"123456"})

            other = app.test_client()
            other.get("/order")
            with other.session_transaction() as sess:
                other_form = {
                    "csrf_token":sess["csrf_token"], "nonce":sess["daily_nonce"],
                    "delivery_option":self.service_date + "|morning", "portions":"1",
                    "building_flat":"Tower B / 1204",
                    "customer_name":"Ananya Sharma", "customer_mobile":"9876543210",
                }
            untrusted = other.post("/order", data=other_form, follow_redirects=False)
            self.assertEqual(untrusted.status_code, 303)
            other_ref = untrusted.headers["Location"].rsplit("/", 1)[-1]
            with app_module.get_db() as con:
                self.assertEqual(con.execute("SELECT otp_required FROM daily_orders WHERE order_ref=?",
                                             (other_ref,)).fetchone()[0],1)

            with app_module.get_db() as con:
                con.execute("UPDATE daily_verified_devices SET expires_at='2026-01-01T00:00:00+05:30'")
            expired = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(expired.status_code,303)
            exp_ref = expired.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                self.assertEqual(con.execute("SELECT otp_required FROM daily_orders WHERE order_ref=?",
                                             (exp_ref,)).fetchone()[0],1)
            with app_module.get_db() as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],0)

    def test_forgetting_saved_details_revokes_a_real_otp_trust(self):
        self.open_menu()
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "test-only",
            "MSG91_OTP_TEMPLATE_ID": "test-template",
        }), patch("daily_orders.requests.post") as sms, patch("daily_orders.requests.get") as verify:
            sms.return_value.status_code = 200
            sms.return_value.json.return_value = {"type": "success"}
            verify.return_value.status_code = 200
            verify.return_value.json.return_value = {"type": "success"}
            first = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            ref = first.headers["Location"].rsplit("/", 1)[-1]
            with self.client.session_transaction() as sess:
                csrf = sess["csrf_token"]
            self.assertEqual(self.client.post(
                "/daily/thanks/"+ref+"/verify-otp",
                data={"csrf_token":csrf, "otp":"123456"}).status_code,303)
            with app_module.get_db() as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],1)
            self.assertIn(b"Ordering as", self.client.get("/order").data)
            forgotten = self.client.post("/daily/forget",data={"csrf_token":csrf})
            self.assertEqual(forgotten.status_code,303)
            self.assertNotIn(b"Ordering as", self.client.get("/order").data)
            with app_module.get_db() as con:
                self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_verified_devices").fetchone()[0],0)
            again = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
            self.assertEqual(again.status_code,303)
            self.assertEqual(sms.call_count,2)
            new_ref=again.headers["Location"].rsplit("/",1)[-1]
            with app_module.get_db() as con:
                row=con.execute("SELECT otp_required,customer_verification FROM daily_orders WHERE order_ref=?",
                                (new_ref,)).fetchone()
            self.assertEqual(tuple(row),(1,"pending"))

    def test_staff_prepare_totals_exclude_unverified_disputed_and_delivered(self):
        self.seed_orders(5)
        with app_module.get_db() as con:
            con.execute("""UPDATE daily_orders SET customer_verification='verified',
                customer_verified_via='sms_otp' WHERE order_ref IN ('TEST-0','TEST-1')""")
            con.execute("UPDATE daily_orders SET status='delivered' WHERE order_ref='TEST-1'")
            con.execute("UPDATE daily_orders SET customer_verification='pending' WHERE order_ref='TEST-2'")
            con.execute("UPDATE daily_orders SET customer_verification='disputed' WHERE order_ref='TEST-3'")
            con.execute("UPDATE daily_orders SET order_type='test' WHERE order_ref='TEST-4'")
        self.staff_login()
        dashboard = self.client.get("/staff?date="+self.service_date)
        self.assertEqual(dashboard.status_code,200)
        self.assertIn(b'Prepare now',dashboard.data)
        self.assertIn(b'All requested</small><span class="big">4</span>',dashboard.data)
        self.assertIn(b'Prepare now',dashboard.data)
        self.assertIn(b'verified</small><span class="big">1</span>',dashboard.data)
        self.assertIn(b'New',dashboard.data)
        self.assertIn(b'Confirmation calls needed</small><span class="big">1</span>',dashboard.data)
        self.assertIn(b'8', dashboard.data)
        self.assertIn(b'4', dashboard.data)

    def test_disputed_order_blocked_and_audit_preserved(self):
        self.open_menu()
        posted = self.client.post("/order", data=self.form_fields(), follow_redirects=False)
        ref = posted.headers["Location"].split("/")[-1]
        csrf = self.staff_login()
        marked = self.client.post("/staff/daily/order/"+ref+"/customer-verification", data={
            "csrf_token": csrf, "action": "dispute",
        })
        self.assertEqual(marked.status_code, 302)
        with app_module.get_db() as con:
            row = con.execute("SELECT customer_verification FROM daily_orders WHERE order_ref=?",
                              (ref,)).fetchone()
            security = con.execute(
                "SELECT device_tag,network_tag,agent_tag FROM daily_order_provenance WHERE order_ref=?",
                (ref,)).fetchone()
            audit = con.execute(
                "SELECT action FROM daily_order_verification_audit WHERE order_ref=?",
                (ref,)).fetchone()
        self.assertEqual(row["customer_verification"], "disputed")
        self.assertEqual(audit["action"], "dispute")
        self.assertEqual(len(security["device_tag"]), 16)
        self.assertEqual(len(security["network_tag"]), 16)
        self.assertEqual(len(security["agent_tag"]), 16)
        blocked = self.client.post("/staff/daily/order/"+ref+"/status", data={
            "csrf_token": csrf, "status": "delivered",
        })
        self.assertEqual(blocked.status_code, 409)
        dashboard = self.client.get("/staff?date="+self.service_date+"&state=disputed")
        self.assertIn(b"Origin clues", dashboard.data)
        self.assertIn(b"Disputed", dashboard.data)
        self.assertIn(ref.encode(), dashboard.data)

    def test_origin_rate_limit_limits_multiple_residents_per_browser(self):
        self.open_menu()
        for i in range(3):
            fields = self.form_fields()
            fields["customer_mobile"] = f"987654321{i}"
            fields["customer_name"] = "Resident " + str(i)
            self.assertEqual(self.client.post("/order", data=fields).status_code, 303)
        blocked = self.client.post("/order", data=self.form_fields())
        self.assertEqual(blocked.status_code, 429)
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM daily_orders").fetchone()[0], 3)
            device_tags = [r[0] for r in con.execute(
                "SELECT device_tag FROM daily_order_provenance").fetchall()]
        self.assertEqual(len(set(device_tags)), 1)

    def test_mobile_and_name_are_required(self):
        self.open_menu()
        fields = self.form_fields()
        fields["customer_name"] = ""
        fields["customer_mobile"] = "123"
        response = self.client.post("/order", data=fields)
        self.assertEqual(response.status_code, 400)

    def test_pasted_indian_mobile_number_keeps_last_digit(self):
        self.open_menu()
        fields = self.form_fields()
        fields["customer_mobile"] = "+91 98765 43210"
        placed = self.client.post("/order", data=fields, follow_redirects=False)
        self.assertEqual(placed.status_code, 303)
        with app_module.get_db() as con:
            order = con.execute("SELECT phone FROM daily_orders ORDER BY id DESC LIMIT 1").fetchone()
        self.assertEqual(order["phone"], "9876543210")

    def test_subscription_menu_matches_weekdays(self):
        self.assertEqual(app_module.FRUITS,
                         {0: "Mosambi", 1: "ABC", 2: "Pineapple", 3: "Orange", 4: "ABC"})
        website = self.client.get("/website")
        self.assertEqual(website.status_code, 200)
        for day, juice in (("MONDAY", "Mosambi"), ("TUESDAY", "ABC"),
                           ("WEDNESDAY", "Pineapple"), ("THURSDAY", "Orange"),
                           ("FRIDAY", "ABC")):
            self.assertIn(f"<small>{day}</small><strong>{juice}</strong>".encode(), website.data)
        self.assertIn(b"Saturday trials are not part of", website.data)
        self.assertNotIn(b"<small>FRIDAY</small><strong>Watermelon</strong>", website.data)

    def test_subscription_phone_paste_with_country_code(self):
        website = self.client.get("/website")
        self.assertIn(b'maxlength="32"', website.data)
        js = self.client.get("/static/app.js")
        self.assertIn(b"normalizeIndianPhone", js.data)
        self.assertIn(b"phoneField.addEventListener('paste'", js.data)
        details = {
            "name": "Ananya Sharma", "phone": "+91 98765 43210",
            "tower": "Tower A", "flat": "1204",
            "plan_days": 5, "delivery_slot": "morning",
            "start_date": self.service_date
        }
        self.assertEqual(app_module.validate_customer_order(details)["phone"], "9876543210")
        details["phone"] = "09876543210"
        self.assertEqual(app_module.validate_customer_order(details)["phone"], "9876543210")

    def test_slot_cutoffs_are_exact_in_india_time(self):
        tz = ZoneInfo("Asia/Kolkata")
        day = date(2026, 11, 23)
        def dt(h, m):
            return datetime.combine(day, time(h, m), tzinfo=tz)
        self.assertEqual(slots_for_date(day, dt(8, 59)), ("morning", "afternoon"))
        self.assertEqual(slots_for_date(day, dt(9, 0)), ("afternoon",))
        self.assertEqual(slots_for_date(day, dt(16, 59)), ("afternoon",))
        self.assertEqual(slots_for_date(day, dt(17, 0)), ())
        self.assertEqual(slots_for_date(day + timedelta(days=1), dt(17, 0)),
                         ("morning", "afternoon"))
        self.assertEqual(slots_for_date(date(2026, 11, 22), dt(17, 0)), ())
        saturday = date(2026, 11, 28)
        def sat_dt(h, m):
            return datetime.combine(saturday, time(h, m), tzinfo=tz)
        self.assertEqual(slots_for_date(saturday, sat_dt(8, 59)), ("morning", "afternoon"))
        self.assertEqual(slots_for_date(saturday, sat_dt(9, 0)), ("afternoon",))
        self.assertEqual(slots_for_date(saturday, sat_dt(17, 0)), ())

    def test_saturday_trial_can_be_ordered_with_named_flavour(self):
        now = app_module.now_ist()
        today = now.date()
        saturday = today + timedelta(days=(5-today.weekday()) % 7)
        if saturday == today and now.time() >= time(17, 0):
            saturday += timedelta(days=7)
        saturday_text = saturday.isoformat()
        csrf = self.staff_login()
        saved = self.client.post("/staff/daily/menu", data={
            "csrf_token": csrf, "service_date": saturday_text,
            "juice": "Trial Juice", "trial_flavour": "Pineapple + Mint",
            "unit_price": "109", "is_open": "yes",
        })
        self.assertEqual(saved.status_code, 302)
        response = self.client.get("/order")
        self.assertIn(b"Trial Juice", response.data)
        self.assertIn(b"Pineapple + Mint", response.data)
        self.assertIn(b"SATURDAY TRIAL", response.data)
        self.assertIn("₹109".encode("utf-8"), response.data)
        with self.client.session_transaction() as sess:
            fields = {
                "csrf_token": sess["csrf_token"], "nonce": sess["daily_nonce"],
                "delivery_option": saturday_text + ("|afternoon" if saturday == today else "|morning"),
                "portions": "2", "building_flat": "Tower C / 1103",
                "customer_name": "Trial Customer", "customer_mobile": "9876543210",
            }
        checkout = self.client.post("/order", data=fields, follow_redirects=False)
        self.assertEqual(checkout.status_code, 303)
        with app_module.get_db() as con:
            order = con.execute("SELECT * FROM daily_orders WHERE service_date=?", (saturday_text,)).fetchone()
        self.assertIsNotNone(order)
        self.assertEqual(order["juice"], "Trial Juice · Pineapple + Mint")
        self.assertEqual(order["unit_price"], 109)
        self.assertEqual(order["total_price"], 218)
        # A later Saturday recipe edit must not rewrite an existing order.
        edited = self.client.post("/staff/daily/menu", data={
            "csrf_token": csrf, "service_date": saturday_text,
            "juice": "Trial Juice", "trial_flavour": "Orange + Ginger",
            "unit_price": "119", "is_open": "yes",
        })
        self.assertEqual(edited.status_code, 302)
        with app_module.get_db() as con:
            old = con.execute("SELECT juice,total_price FROM daily_orders WHERE service_date=?",
                              (saturday_text,)).fetchone()
        self.assertEqual(old["juice"], "Trial Juice · Pineapple + Mint")
        self.assertEqual(old["total_price"], 218)

    def test_trial_requires_flavour_and_saturday_only(self):
        today = app_module.now_ist().date()
        saturday = today + timedelta(days=(5-today.weekday()) % 7)
        if saturday == today and app_module.now_ist().time() >= time(17, 0):
            saturday += timedelta(days=7)
        csrf = self.staff_login()
        base = {"csrf_token": csrf, "unit_price": "99", "is_open": "yes"}
        missing_name = self.client.post("/staff/daily/menu", data={
            **base, "service_date": saturday.isoformat(), "juice": "Trial Juice",
            "trial_flavour": "",
        })
        self.assertEqual(missing_name.status_code, 400)
        wrong_day = self.client.post("/staff/daily/menu", data={
            **base, "service_date": self.service_date, "juice": "Trial Juice",
            "trial_flavour": "Pineapple + Mint",
        })
        self.assertEqual(wrong_day.status_code, 400)
        sunday = saturday + timedelta(days=1)
        sunday_order = self.client.post("/staff/daily/menu", data={
            **base, "service_date": sunday.isoformat(), "juice": "Trial Juice",
            "trial_flavour": "Pineapple + Mint",
        })
        self.assertEqual(sunday_order.status_code, 400)

    def test_main_and_legacy_routes(self):
        self.open_menu()
        landing = self.client.get("/")
        self.assertEqual(landing.status_code, 200)
        self.assertIn(b"Visit Website", landing.data)
        self.assertIn(b"Order Juice", landing.data)
        self.assertIn(b'href="/website"', landing.data)
        self.assertIn(b'href="/order"', landing.data)
        self.assertEqual(self.client.post("/").status_code, 405)
        self.assertIn(b"Number of portions", self.client.get("/order").data)
        self.assertIn(b"Number of portions", self.client.get("/daily").data)
        website = self.client.get("/website")
        self.assertEqual(website.status_code, 200)
        self.assertIn(b'pf-hero-headline', website.data)
        self.assertIn(b'Fresh juice.', website.data)
        self.assertIn(b"Order Daily Juice", website.data)
        self.assertEqual(self.client.get("/subscriptions").status_code, 200)
        self.staff_login()
        self.assertIn(b"PureFruit", self.client.get("/staff").data)
        self.assertEqual(self.client.get("/staff/subscriptions").status_code, 200)

    def test_staff_dashboard_hides_legacy_and_highlights_slots_portions(self):
        self.open_menu()
        self.seed_orders(1)
        with app_module.get_db() as con:
            # Older daily orders predate the customer-name/mobile fields.
            con.execute("""INSERT INTO daily_orders
                (order_ref,nonce,created_at,service_date,juice,portions,unit_price,
                 total_price,delivery_slot,building_flat,updated_at)
                VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                ("LEGACY-OLD-1", "legacy-nonce-1", "2026-11-22T09:00:00",
                 self.service_date, "Pineapple", 2, 99, 198,
                 "afternoon", "Legacy tower / 100", "2026-11-22T09:00:00"))
        self.staff_login()
        page = self.client.get("/staff?date=" + self.service_date)
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Sample Daily Customer", page.data)
        self.assertIn(b"TEST-0", page.data)
        self.assertNotIn(b"LEGACY-OLD-1", page.data)
        self.assertNotIn(b'Legacy order', page.data)
        self.assertNotIn(b'href="/staff/subscriptions"', page.data)
        self.assertIn(b'href="/staff"', page.data)
        self.assertIn(b'class="big-slot">8', page.data)
        self.assertIn(b'class="big-portions">1</span>', page.data)
        self.assertIn(b".order-table .big-slot", page.data)
        self.assertIn(b".order-table .big-portions", page.data)
        self.assertIn("8–9 AM".encode("utf-8"), page.data)
        self.assertIn(b"Save type", page.data)
        self.assertIn(b"class=\"type-badge actual\">ACTUAL", page.data)
        csv = self.client.get("/staff/daily.csv?date=" + self.service_date)
        self.assertEqual(csv.status_code, 200)
        self.assertIn(b"TEST-0", csv.data)
        self.assertNotIn(b"LEGACY-OLD-1", csv.data)
        # Old records are preserved in the database, not deleted.
        with app_module.get_db() as con:
            self.assertEqual(con.execute(
                "SELECT COUNT(*) FROM daily_orders WHERE order_ref='LEGACY-OLD-1'"
            ).fetchone()[0], 1)

    def test_compact_staff_dashboard_has_status_colors_filters_and_pagination(self):
        self.seed_orders(27)
        with app_module.get_db() as con:
            con.execute("UPDATE daily_orders SET status='delivered' WHERE order_ref='TEST-0'")
            con.execute("""UPDATE daily_orders SET payment_status='paid',payment_method='upi',
                paid_at='2026-11-24T08:00:00' WHERE order_ref='TEST-1'""")
            con.execute("UPDATE daily_orders SET payment_status='pending_verification' WHERE order_ref='TEST-2'")
            con.execute("UPDATE daily_orders SET status='preparing' WHERE order_ref='TEST-3'")
        self.staff_login()
        response = self.client.get("/staff?date=" + self.service_date)
        self.assertEqual(response.status_code, 200)
        self.assertIn(b"Showing 20 of 27 matching orders", response.data)
        self.assertIn(b"Page 1 of 2", response.data)
        self.assertIn(b"state-new", response.data)
        self.assertIn(b"chip-new", response.data)
        self.assertIn(b"chip-paid", response.data)
        self.assertIn(b"chip-delivered", response.data)
        self.assertIn(b"chip-reported", response.data)
        self.assertIn(b'<details class="box menu-box"', response.data)
        self.assertIn(b"grid-column:2;grid-row:3;border-top:1px solid #eee", response.data)
        self.assertIn(b"<summary>More</summary>", response.data)
        self.assertIn(b"min-height:27px", response.data)
        self.assertNotIn(b"Customer-wise summary", response.data)
        page2 = self.client.get("/staff?date="+self.service_date+"&page=2")
        self.assertIn(b"Showing 7 of 27 matching orders", page2.data)
        self.assertIn(b"Page 2 of 2", page2.data)
        delivered = self.client.get("/staff?date="+self.service_date+"&state=delivered")
        self.assertIn(b"Showing 1 of 1 matching orders", delivered.data)
        self.assertIn(b"TEST-0", delivered.data)
        self.assertNotIn(b"TEST-1", delivered.data)
        paid = self.client.get("/staff?date="+self.service_date+"&state=paid")
        self.assertIn(b"TEST-1", paid.data)
        reported = self.client.get("/staff?date="+self.service_date+"&state=reported")
        self.assertIn(b"TEST-2", reported.data)
        preparing = self.client.get("/staff?date="+self.service_date+"&state=preparing")
        self.assertIn(b"TEST-3", preparing.data)
        afternoon = self.client.get("/staff?date="+self.service_date+"&slot=afternoon")
        self.assertIn(b"Showing 0 of 0 matching orders", afternoon.data)

    def test_staff_dashboard_security_readiness_never_leaks_keys(self):
        self.staff_login()
        page = self.client.get("/staff?date="+self.service_date)
        self.assertEqual(page.status_code,200)
        self.assertIn(b"Order security",page.data)
        self.assertIn(b"OTP diagnostics: 2026-12-08.3-legacy-customer-history",page.data)
        self.assertIn(b"No OTP checkout",page.data)
        self.assertNotIn(b"private-test-widget-token",page.data)
        with patch.dict(os.environ, {
            "MSG91_AUTH_KEY": "private-test-authkey",
            "MSG91_WIDGET_ID": "test-widget",
            "MSG91_WIDGET_TOKEN_AUTH": "private-test-widget-token",
        }):
            secure = self.client.get("/staff?date="+self.service_date)
            self.assertEqual(secure.status_code,200)
            self.assertIn(b"Legacy SMS OTP testing",secure.data)
            self.assertIn(b"Customer checkout has no mandatory OTP or payment",secure.data)
            self.assertNotIn(b"private-test-authkey",secure.data)
            self.assertNotIn(b"private-test-widget-token",secure.data)
        anonymous=app.test_client().get("/staff?date="+self.service_date)
        self.assertEqual(anonymous.status_code,302)

    def test_customer_history_moved_to_private_page(self):
        self.open_menu()
        self.client.post("/order", data=self.form_fields())
        self.staff_login()
        dashboard = self.client.get("/staff?date="+self.service_date)
        self.assertEqual(dashboard.status_code, 200)
        self.assertIn(b'href="/staff/customers"', dashboard.data)
        self.assertNotIn(b"Customer-wise summary", dashboard.data)
        page = self.client.get("/staff/customers")
        self.assertEqual(page.status_code, 200)
        self.assertIn(b"Customer History", page.data)
        self.assertIn(b"Ananya Sharma", page.data)
        self.assertIn(b"9876543210", page.data)
        search = self.client.get("/staff/customers?q=9876543210")
        self.assertIn(b"Ananya Sharma", search.data)
        missing = self.client.get("/staff/customers?q=nobody")
        self.assertNotIn(b"Ananya Sharma", missing.data)
        other_browser = app.test_client()
        self.assertEqual(other_browser.get("/staff/customers").status_code, 302)

    def test_consistent_bottle_brand_on_entry_website_and_daily_order(self):
        self.open_menu()
        landing = self.client.get("/")
        website = self.client.get("/website")
        order = self.client.get("/order")
        for response in (landing, website, order):
            self.assertEqual(response.status_code, 200)
            self.assertIn(b"pf-branded", response.data)
            self.assertIn(b"brand.css", response.data)
            self.assertIn(b"pf-wordmark__pure", response.data)
            self.assertIn(b"pf-wordmark__fruit", response.data)
            self.assertIn(b">PURE</span>", response.data)
            self.assertIn(b">Fruit</span>", response.data)
        for response in (landing, website):
            self.assertIn(b"purefruit-five-bottles.webp", response.data)
        self.assertIn(b"Visit Website", landing.data)
        self.assertIn(b"Order Juice", landing.data)
        self.assertIn(b'href="/website"', landing.data)
        self.assertIn(b'href="/order"', landing.data)
        self.assertIn(b"pf-bottle-lineup", landing.data)
        self.assertIn(b"pf-script", website.data)
        self.assertIn(b"pf-hero-headline", website.data)
        self.assertIn(b"Fresh juice.", website.data)
        self.assertIn(b"Nothing extra.", website.data)
        self.assertEqual(website.data.count(b'class="pf-hero-headline"'), 1)
        self.assertNotIn(b'<h1 class="pf-hero-headline"><span class="pf-caps">PURE</span>', website.data)
        self.assertIn(b'class="checkout-dock"', order.data)
        self.assertIn(b"Number of portions", order.data)
        self.assertIn(b"purefruit-five-bottles.webp", order.data)
        self.assertIn(b"aspect-ratio:2/1", order.data)
        stylesheet = self.client.get("/static/brand.css")
        self.assertEqual(stylesheet.status_code, 200)
        self.assertIn(b"Montserrat", stylesheet.data)
        self.assertIn(b"Allura", stylesheet.data)
        self.assertIn(b"pf-wordmark", stylesheet.data)
        self.assertIn(b"pf-order-brand", stylesheet.data)


    def test_investigated_signature_blocks_subscription_with_audited_warning(self):
        # Only the exact historical IP+UA is reviewed; no broad IP-only ban.
        self.client.get("/website")
        with self.client.session_transaction() as sess:
            csrf = sess["csrf_token"]
        ua=("Mozilla/5.0 (Linux; Android 10; K) AppleWebKit/537.36 "
            "(KHTML, like Gecko) Chrome/158.0.0.0 Mobile Safari/537.36")
        data={
            "name":"Genuine Test Resident", "phone":"9876543210",
            "tower":"Tower B", "flat":"1204", "plan_days":5,
            "delivery_slot":"morning",
            "start_date":app_module.next_available_day().isoformat(),
        }
        with app_module.get_db() as con:
            before=con.execute("SELECT COUNT(*) FROM orders").fetchone()[0]
            before_audit=con.execute("SELECT COUNT(*) FROM order_security_events").fetchone()[0]
        result=self.client.post("/api/upi/orders",json=data,
            headers={"X-CSRF-Token":csrf},
            environ_overrides={"REMOTE_ADDR":"183.82.132.102","HTTP_USER_AGENT":ua})
        self.assertEqual(result.status_code,403)
        self.assertTrue(result.get_json()["security_hold"])
        self.assertIn("YOUR GAME IS OVER",result.get_json()["error"])
        self.assertIn("We will be filing a cyber fraud complaint shortly",result.get_json()["error"])
        self.assertNotIn("A CYBER COMPLAINT IS ALREADY FILED",result.get_json()["error"])
        with app_module.get_db() as con:
            self.assertEqual(con.execute("SELECT COUNT(*) FROM orders").fetchone()[0],before)
            self.assertEqual(con.execute("SELECT COUNT(*) FROM order_security_events").fetchone()[0],before_audit+1)
        with app.test_request_context("/api/upi/orders",
             environ_overrides={"REMOTE_ADDR":"183.82.132.102",
                                "HTTP_USER_AGENT":"Different browser on same shared IP"}):
            self.assertFalse(app_module.historical_review_match())
        js=self.client.get("/static/app.js")
        self.assertIn(b"result.security_hold",js.data)
        self.assertIn(b"window.alert",js.data)

    def test_known_subscription_browser_cookie_is_reviewed_after_ip_change(self):
        from daily_orders import REVIEW_SUBSCRIPTION_REF
        import hashlib
        token="a"*64
        hashed=hashlib.sha256(token.encode("ascii")).hexdigest()
        with app_module.get_db() as con:
            con.execute("""INSERT OR REPLACE INTO customer_order_devices
                (order_ref,device_hash,linked_at) VALUES (?,?,?)""",
                (REVIEW_SUBSCRIPTION_REF,hashed,"2026-12-07T20:00:00+05:30"))
        try:
            with app.test_request_context("/api/upi/orders",
                 headers={"Cookie":"purefruit_customer_device="+token,
                          "User-Agent":"Changed browser signature"},
                 environ_overrides={"REMOTE_ADDR":"198.51.100.1"}):
                self.assertTrue(app_module.historical_review_match())
            self.open_menu()
            with patch.dict(os.environ, {"PUREFRUIT_ORDER_MODE":"frictionless"}):
                self.client.set_cookie("purefruit_customer_device",token)
                fields=self.form_fields()
                placed=self.client.post("/order",data=fields,follow_redirects=False)
                self.assertEqual(placed.status_code,303)
                ref=placed.headers["Location"].rsplit("/",1)[-1]
                with app_module.get_db() as con:
                    row=con.execute("SELECT risk_level,risk_reason FROM daily_orders WHERE order_ref=?",
                                    (ref,)).fetchone()
                self.assertEqual(tuple(row),("hold","Prior investigated subscription browser"))
                self.assertIn(b"YOUR GAME IS OVER",self.client.get(placed.headers["Location"]).data)
        finally:
            with app_module.get_db() as con:
                con.execute("DELETE FROM customer_order_devices WHERE order_ref=?", (REVIEW_SUBSCRIPTION_REF,))

    def test_subscription_prices_and_bottle_hero_are_live(self):
        self.assertEqual(app_module.PLANS, {5: 475, 20: 1800})
        config_response = self.client.get("/api/checkout-config")
        self.assertEqual(config_response.status_code, 200)
        data = config_response.get_json()
        self.assertEqual(data["regular_plans"], {"5": 475, "20": 1800})
        self.assertNotIn("10", data["plans"])
        self.assertEqual(data["plans"], {"5": 475, "20": 1800})
        website = self.client.get("/website")
        self.assertEqual(website.status_code, 200)
        self.assertIn(b"purefruit-five-bottles.webp", website.data)
        self.assertIn("₹475".encode("utf-8"), website.data)
        self.assertIn("₹1800".encode("utf-8"), website.data)
        self.assertNotIn(b'value="10"', website.data)
        self.assertIn(b"Seasonal fruit comes first", website.data)
        self.assertIn(b"indicative, not fixed", website.data)
        self.assertIn(b"Pomegranate juice", website.data)
        self.assertIn(b"Trial Juice", website.data)
        self.assertIn(b"Order Saturday Trial", website.data)
        self.assertIn(b"COMING SOON", website.data)
        self.assertIn(b"PARAMPRAKASH RAJENDRA MANDLOI KARTA", website.data)
        self.assertIn(b"9619140077", website.data)
        self.assertNotIn(b"GREENRISE BUZZ PRIVATE LIMITED", website.data)
        self.assertNotIn(b"GreenRise Buzz", website.data)
        self.assertIn(b"Mosambi &amp; orange", website.data)
        self.assertIn("2–3 hours".encode("utf-8"), website.data)
        hero = self.client.get("/static/fruit/purefruit-five-bottles.webp")
        self.assertEqual(hero.status_code, 200)
        self.assertEqual(hero.mimetype, "image/webp")
        self.assertGreater(len(hero.data), 15000)

    def test_new_subscription_checkout_amounts_and_old_orders_kept(self):
        self.assertEqual(app_module.price_for_plan(5), 475)
        self.assertEqual(app_module.price_for_plan(20), 1800)
        self.assertTrue(app_module.allowed_saved_subscription_amount(5, 599))
        self.assertTrue(app_module.allowed_saved_subscription_amount(10, 1099))
        self.assertTrue(app_module.allowed_saved_subscription_amount(10, 824))
        self.assertTrue(app_module.allowed_saved_subscription_amount(20, 1999))
        self.assertFalse(app_module.allowed_saved_subscription_amount(10, 999))
        old_order = {
            "order_ref": "PF-LEGACY10-123456",
            "payment_method": "upi_qr",
            "plan_days": 10,
            "price": 1099,
        }
        uri = app_module.create_upi_uri(old_order)
        self.assertIn("am=1099.00", uri)
        self.assertIn("pa=9619140077-huf%40ybl", uri)

    def test_staff_modifications_require_csrf(self):
        no_login = self.client.post("/staff/daily/menu", data={"juice": "ABC"})
        self.assertEqual(no_login.status_code, 302)
        self.staff_login()
        bad = self.client.post("/staff/daily/menu", data={"juice": "ABC"})
        self.assertEqual(bad.status_code, 403)
        bad_delete = self.client.post("/staff/daily/order/TEST-0/delete", data={"confirm_ref": "TEST-0"})
        self.assertEqual(bad_delete.status_code, 403)
        bad_type = self.client.post("/staff/daily/order/TEST-0/type", data={"order_type": "test"})
        self.assertEqual(bad_type.status_code, 403)


if __name__ == "__main__":
    unittest.main()
