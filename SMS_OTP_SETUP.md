# PureFruit SMS OTP activation (daily orders)

SMS OTP uses MSG91's SendOTP and VerifyOTP APIs. It replaces WhatsApp-based confirmation for new daily juice orders **only after both Railway variables below are configured**. Subscription payments and historic daily orders remain unchanged.

## MSG91 prerequisites

1. Create or sign into an MSG91 business account at https://msg91.com/ and set up SMS OTP.
2. Complete the appropriate Indian DLT entity, sender ID and SMS template registration/approval for business SMS as required by your provider. Follow MSG91 account instructions (some OTP widget routes may use provider-managed templates; this integration uses **SendOTP**, not the OTP widget).
3. In MSG91's OTP templates, create a template that contains the exact `##OTP##` placeholder. Example text: `Your PureFruit order confirmation code is ##OTP##. Valid for 5 minutes. Do not share this code.` Use the corresponding approved DLT content. Obtain the OTP template's `template_id`.
4. Obtain an MSG91 **authkey** with access to SendOTP and VerifyOTP.
5. In **Railway → PureFruit → Variables**, set:
   - `MSG91_AUTH_KEY` = secret authkey (NEVER put it in GitHub or send it in chat).
   - `MSG91_OTP_TEMPLATE_ID` = the OTP template ID (not the DLT content template ID).
   Both are required. Deploy/redeploy the service after saving.
6. Confirm the latest GitHub commit is running, then test a new order with a real test mobile number, verify an incorrect OTP cannot be accepted, and verify the real SMS OTP can confirm it. Confirm staff cannot mark an unverified order Preparing or Delivered.
7. Test failure modes: missing SMS / wrong number / expired code / repeated resend; check SMS provider delivery logs. Never use a production number without its owner's permission.

## What the customer sees

- On the **first order from a new browser**, POST /order creates a pending request and sends a six-digit SMS to the customer's mobile.
- After successful OTP verification, PureFruit trusts that specific browser, mobile number, customer name **and flat** for **90 days**.
- When a returning customer places an order from that browser with all the same details, the order is confirmed automatically **without another SMS**.
- New device, changed mobile/name/flat, expired trust, or choosing "Forget saved details on this device" requires a fresh OTP.
- **Saved customer details from before SMS verification do not count as verified.**
- The next page shows a six-digit SMS form, expiring after 5 minutes, plus a resend option after 60 seconds; maximum 3 sends per order, 5 OTP verification attempts between sends.
- SMS verification succeeds only through MSG91's response; the submitted OTP is not saved in the database or rendered in HTML.
- Only the browser that started the order can submit the code; a shared order URL cannot independently verify.
- Verified orders become dispatchable. Unverified orders remain held, even if they report payment. Payment is still optional and follows OTP verification.
- On the staff dashboard, **Prepare now · verified** is the sum of active, verified, undelivered portions. **All requested** and **Awaiting verification · hold** are shown separately; preparation must be based on the verified portion count only, whether paid or unpaid.
- Repeat orders are still subject to the normal anti-abuse limit (three orders per browser within an hour).

## Until MSG91 is configured

With either provider variable missing, SMS cannot be sent, so **new daily orders remain subject to manual confirmation by phone call** (no WhatsApp confirmation). Staff must only confirm a phone call actually completed; there is no automatic trust. This is an intentional no-outage transition and should not be mistaken for OTP having gone live.

Staff cannot manually override a new OTP-required order after MSG91 is configured. Old records that predate OTP retain manual phone verification.

## Security and operations

- Do not email or print OTPs; never store OTP plaintext or MSG91 authkey in source control.
- Resend is throttled to 60 seconds; per-target and per-browser ordering limits reduce SMS pumping risks. Evaluate a CAPTCHA and provider-side anti-fraud limits if abuse continues.
- OTP verifies control of a phone number, not a person's identity. If a resident reports misuse, preserve the disputed order and provider delivery records.
- The application stores provider delivery status and short-lived, pseudonymous order-origin tags, not raw OTP values.

API references:
- SendOTP: https://docs.msg91.com/otp/sendotp
- Verify OTP: https://docs.msg91.com/en/otp/verify-otp
- DLT information: https://msg91.com/en/help/dlt-registration-in-india/dlt-content-template-faqs
