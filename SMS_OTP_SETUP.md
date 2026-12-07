# PureFruit OTP activation — MSG91 Widget (default SMS, no own DLT template)

PureFruit now supports MSG91's **OTP Widget REST APIs** directly from Flask. Customers
see the existing compact PureFruit six-digit OTP form, not a separate Widget popup.
Only after an actual verified mobile response from MSG91 does staff see a confirmed
order and include its portions in **Prepare now · verified**.

## Do this in MSG91

1. Open **Widgets → SecureOTPWidget0PHF** (use the actual widget you created).
2. Under **Widget Settings**, choose mobile-number OTP and **six digits**. SMS
   is the primary channel. For the default MSG91 SMS template, keep **Use Default
   Configuration** and no fallback channel. Enable **India only** under Country
   Wise Restriction if only serving Indian numbers. Skip Demo Credentials for live.
3. Under **Tokens**, rotate any token that appeared in public/shared screenshots
   and select the new widget token under **Client Side Integration**. Its value
   is used **server-side** by PureFruit; it is **never placed in page HTML**.
4. On **Server Side Integration**, click **Get Authkey** to generate an account
   API key. Treat this as sensitive: never post its value in chat, screenshots,
   repository code, or website HTML.
5. MSG91's default Widget SMS template can work before registering your own
   DLT entity/template, subject to your MSG91 account's live SMS eligibility.
   Confirm message pricing and provider wallet balance.

## Activate in Railway

In **Railway → PureFruit → Variables**, add the two server-side settings below:

| Variable | Value |
|---|---|
| `MSG91_AUTH_KEY` | Private MSG91 account authkey from Server Side Integration |
| `MSG91_WIDGET_ID` | Widget ID from Client Side Integration |
| `MSG91_WIDGET_TOKEN_AUTH` | Optional for this Flask server-side flow; used only by MSG91's client-side SDK, not sent by PureFruit |

Do **not** set `MSG91_OTP_TEMPLATE_ID` for the default Widget setup. That variable
is for the older DLT-template SendOTP API. When `MSG91_AUTH_KEY` and
`MSG91_WIDGET_ID` are configured, Widget mode takes priority for new orders.
The server now authenticates sendOtp and verifyOtp with the private account
`authkey` request header; it does not depend on the separate client widget
token, so rotated widget tokens cannot break this backend flow.

## Important: MSG91 Widget default CAPTCHA blocks backend REST OTP

MSG91's [Widget API notes](https://docs.msg91.com/otp-widget) state that
**CAPTCHA validation and Invisible OTP are not supported** in direct REST API
calls; both must be off for the current Flask server-to-server OTP flow.
MSG91's help page also says new widgets may have reCAPTCHA enabled by default.
If an order displays **SMS not sent**, check
**MSG91 → Widgets → SecureOTPWidget0PHF → Widget Settings** for these features,
and **OTP Widget/SDK → Logs** for "Invalid Captcha Token" or another rejection.

Disabling CAPTCHA removes one provider-level protection against automated SMS
pumping. PureFruit retains CSRF, honeypot, 3 orders/hour/browser and
3 orders/hour/target mobile, but an attacker could still rotate browsers and
phone numbers. Add a separate bot challenge before significantly expanding
volume; prefer MSG91's client SDK with working CAPTCHA if these protections
are insufficient. Do not disable anti-abuse safeguards merely to bypass an
unexplained error: verify the exact failed attempt in provider logs first.

## SMS delivery and one-time-code autofill

- The OTP input appears **on the next step immediately after submitting /order**.
  It is shown even when an SMS send fails, but verification stays disabled
  until MSG91 accepts an SMS send request. The order remains unconfirmed.
- Staff's private dashboard shows "SMS send failures" and safe error categories,
  including "Widget ID rejected", authkey rejections, and SMS service issues.
  For unknown MSG91 application-level rejections, it shows the provider's reason
  only when every word belongs to a fixed safe vocabulary and the message has
  no digits or special identifiers; otherwise it shows a safe response type
  and message length. It never stores raw provider response bodies, customer
  mobile numbers, account keys, OTPs or opaque request IDs in diagnostics.
  After deploying version 2026-12-07.5-msg91-errors, the customer can use
  a remaining resend attempt on the same order for more detailed diagnostics.
- An accepted MSG91 request is not proof of SMS delivery. To diagnose a missing
  SMS, check **MSG91 → OTP Widget/SDK → Widget Logs** for the order time.
  Confirm India SMS is selected, the widget ID and token are correct and
  the account is eligible for live sends. Check Spam/Blocked SMS on the phone.
- PureFruit enables `autocomplete="one-time-code"` (native iOS/Android
  autofill suggestions) and conditionally listens via Android's WebOTP API.
  When a six-digit code fills, the browser can submit it automatically.
  **Automatic SMS reading is not guaranteed**: WebOTP requires an
  origin-bound SMS formatted with a final line like
  `@www.purefruit.in #123456`. MSG91's default template may not include
  that line. Do not silently change the provider's default SMS without
  checking MSG91's approved template/registration rules. Manual entry
  always remains available.
- The order screen now explicitly says SMS verification is necessary
  **only on the first order** from that browser for the specific mobile,
  name and flat. Reverification is required when the browser or details
  change or trust expires after 90 days.

## Test before relying on it

1. Confirm the latest deployment in Railway; use a consenting real Indian mobile.
2. Open /order in a new browser (with no previous trust). Place one **test**
   order. Confirm an SMS arrives; order remains pending.
3. Enter the wrong code: no dispatch. Enter the correct code: the order becomes
   verified and staff's **Prepare now · verified** tally increases. Payment
   remains optional.
4. Order again using the same name, mobile, flat and browser: no further OTP.
5. Order on another browser, change flat or select **Forget saved details**:
   SMS OTP is required again.
6. Try expired codes, too many attempts, SMS delivery failure and provider
   errors; all should fail closed, never silently confirm an order.
7. Review MSG91 Widget logs and Railway deployment logs for provider rejection
   reasons (do not log OTPs or auth credentials).

The website enforces a five-minute acceptance limit even if MSG91's Widget
provider-level code lifetime is longer (MSG91 currently lists a 15-minute
minimum Widget expiry). Send cooldown is 60 seconds; max 3 SMS sends per order,
5 incorrect checks per send.

## Exact verification sequence

1. Flask backend calls `POST /api/v5/widget/sendOtp` using the private MSG91
   account authkey in the request header, mobile with country code, and widget ID. Store only the provider's
   opaque `reqId` against the **pending** order.
2. Flask backend calls `POST /api/v5/widget/verifyOtp` with `reqId` and
   customer's OTP; receives a short-lived JWT access token on success.
3. Flask backend calls `POST /api/v5/widget/verifyAccessToken` with its
   private `authkey` and JWT. It requires `type=success` and an EXACT
   match to the **order's Indian mobile number** before confirming.
4. Only then store a 90-day, per-browser trust record bound to mobile, name
   and delivery flat. Changing any of those details or browsers requires a new
   OTP. Existing saved details from before OTP are *not* trusted.
5. Staff should prepare only the verified-portion tally. Disputed or pending
   orders are held. This verifies control of a mobile number, not a person's
   legal identity.

If any Widget variable is missing, existing manual phone verification is
retained for new orders, rather than pretending SMS verification is active.
Previously started orders using old SendOTP retain their original verification
path when those legacy credentials are still available.

Official provider docs:
- https://docs.msg91.com/otp-widget
- https://docs.msg91.com/en/otp-widget/send-otp-1/send-otp
- https://docs.msg91.com/en/otp-widget/verify-otp
- https://docs.msg91.com/en/otp-widget/verify-access-token
- https://msg91.com/help/sendotp/how-to-integrate-the-new-login-with-otp-widget/msg91-otp-widget-subscription-
