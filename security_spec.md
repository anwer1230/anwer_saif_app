# Firestore Security Specification (Phase 0 TDD)

## 1. Data Invariants
1. **Default Deny:** Every path not explicitly matched is denied (`allow read, write: if false`).
2. **No Secrets in Firestore:** `saved_phone_numbers` stores only phone numbers, display names, `is_default`, `has_saved_2fa` boolean flag, timestamps, and `ownerId` — never `two_factor_secret`.
3. **Verified Identity & Admin Isolation:** All reads and writes require a signed-in, email-verified Firebase user (`request.auth.token.email_verified == true`). PII collections (`saved_phone_numbers`, `verification_codes`, `telegram_verification_codes`) allow access only to the document owner (`resource.data.ownerId == request.auth.uid`) or verified admin (`anwerfoud80@gmail.com` or doc in `/admins/{uid}`).
4. **Immutable Ownership & Timestamps:** `ownerId` and `createdAt` cannot change on update; `createdAt` and `updatedAt` must equal `request.time`.
5. **Path & Size Guards:** Every single-document operation validates `isValidId(id)` (`^[a-zA-Z0-9_\-]+$`, max 128 chars). Every string field enforces `.size()` limits, and `hasAll`/`hasOnly` prevent shadow fields.

## 2. The "Dirty Dozen" Attack Payloads (All Must Return `PERMISSION_DENIED`)
1. **Unauthenticated Read** on `/saved_phone_numbers/201120945094`.
2. **Unverified Admin Email Spoof** (`email: "anwerfoud80@gmail.com"`, `email_verified: false`) attempting write on `/saved_phone_numbers/201120945094`.
3. **Shadow Field Injection** (`two_factor_secret: "secret123"` or `isAdmin: true`) inside `/saved_phone_numbers/201120945094`.
4. **Cross-User PII Read** (non-admin verified user reading another user's `/saved_phone_numbers/{phoneId}`).
5. **OwnerId Spoofing on Create** (`ownerId: "victim-uid"` when `request.auth.uid == "attacker-uid"`).
6. **OwnerId Mutation on Update** changing `ownerId` from owner to attacker.
7. **Blanket List Query** without owner filter by non-admin user on `/saved_phone_numbers`.
8. **ID Poisoning** creating `/saved_phone_numbers/` with 200-char or symbol-laden ID (`a$b/c`).
9. **Value Poisoning** updating `account_name` with a boolean (`true`) or 500-char string.
10. **Forged Timestamp** creating a record with client `createdAt` != `request.time`.
11. **Self-Assigned Admin** creating `/admins/{uid}` with `{ uid, role: "admin" }` from client SDK.
12. **Cross-User Verification Code Read** reading another user's `/telegram_verification_codes/{codeId}`.
