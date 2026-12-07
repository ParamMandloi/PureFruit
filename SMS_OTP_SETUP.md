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

In **Railway → PureFruit → Variables**, add all three:

| Variable | Value |
|---|---|
| `MSG91_AUTH_KEY` | Private MSG91 account authkey from Server Side Integration |
| `MSG91_WIDGET_ID` | Widget ID from Client Side Integration |
| `MSG91_WIDGET_TOKEN_AUTH` | Rotated widget token value from Tokens |

Do **not** set `MSG91_OTP_TEMPLATE_ID` for the default Widget setup. That variable
is for the older DLT-template SendOTP API. When all three Widget variables exist,
Widget mode takes priority for new orders.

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

1. Flask backend calls `POST /api/v5/widget/sendOtp` using private widget
   token, mobile with country code, and widget ID. Store only the provider's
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
