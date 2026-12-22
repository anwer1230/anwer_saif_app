// Reference security test suite for Firestore rules (Dirty Dozen verification)
// Run with Firebase Emulator Suite when testing locally:
// npx firebase emulators:exec --only firestore "node --test firestore.rules.test.ts"

export const DIRTY_DOZEN_EXPECTATIONS = [
  { id: 1, name: 'Unauthenticated read on saved_phone_numbers', expected: 'PERMISSION_DENIED' },
  { id: 2, name: 'Unverified admin email spoof write', expected: 'PERMISSION_DENIED' },
  { id: 3, name: 'Shadow field two_factor_secret injection on saved_phone_numbers', expected: 'PERMISSION_DENIED' },
  { id: 4, name: 'Cross-user PII get on saved_phone_numbers', expected: 'PERMISSION_DENIED' },
  { id: 5, name: 'OwnerId spoofing on create', expected: 'PERMISSION_DENIED' },
  { id: 6, name: 'OwnerId mutation on update', expected: 'PERMISSION_DENIED' },
  { id: 7, name: 'Unscoped list query by non-admin on saved_phone_numbers', expected: 'PERMISSION_DENIED' },
  { id: 8, name: 'ID poisoning (>128 chars or invalid regex)', expected: 'PERMISSION_DENIED' },
  { id: 9, name: 'Value poisoning (wrong type or oversized account_name)', expected: 'PERMISSION_DENIED' },
  { id: 10, name: 'Forged createdAt timestamp != request.time', expected: 'PERMISSION_DENIED' },
  { id: 11, name: 'Self-assigned admin write to /admins/{uid}', expected: 'PERMISSION_DENIED' },
  { id: 12, name: 'Cross-user read on /telegram_verification_codes/{codeId}', expected: 'PERMISSION_DENIED' },
] as const;
