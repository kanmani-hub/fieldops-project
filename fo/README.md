# FieldOps unified mobile app

This is a standalone Expo Router app for customer, technician, and super admin accounts. It uses the existing FieldOps API and a separate `fo` SecureStore token namespace. Existing mobile apps are not modified.

## Configure and run

1. Copy `.env.example` to `.env` and set `EXPO_PUBLIC_API_BASE_URL` to the API origin reachable from the device. Android emulator uses `http://10.0.2.2:8000`; iOS simulator uses `http://localhost:8000`; physical phones need the development computer's LAN IP and a shared network.
2. Set `EXPO_PUBLIC_OLA_MAPS_API_KEY` for map features. Restrict this client key in the Ola Maps console.
3. From this folder, run `npm install`, then `npm run start`.

Use HTTPS for staging and production. The API base URL and map key are provided through Expo public environment variables; never put access or refresh tokens in environment variables.

## Android and iOS builds

The app configuration contains Android and iOS identifiers, native permissions, deep-link scheme, camera, notifications, location tracking, and encrypted offline SQLite settings. `npm run prebuild:android`, `npm run prebuild:ios`, or `npm run prebuild:all` generates native projects from that configuration. Local iOS project generation and Xcode builds require macOS; the EAS cloud build works from Windows.

For cloud builds, create or attach this app to an Expo EAS project with `npx eas-cli@latest init`, then add `EXPO_PUBLIC_API_BASE_URL` and `EXPO_PUBLIC_OLA_MAPS_API_KEY` to each EAS environment (development, preview, production). Set `EXPO_PUBLIC_EAS_PROJECT_ID` to the assigned project ID when using a separate build environment. From this directory:

- Android development APK: `npx eas-cli@latest build --platform android --profile development`
- iOS simulator build: `npx eas-cli@latest build --platform ios --profile development`
- Android and iOS internal preview: `npx eas-cli@latest build --platform all --profile preview`
- Store builds: `npx eas-cli@latest build --platform all --profile production`

Apple distribution requires an Apple Developer account and signing credentials. EAS can create and manage the signing credentials during the first iOS distribution build. Android store submission uses the production AAB; the submit profile targets the internal Play track.

## Sign-in and role routing

All roles use `/auth/login`, MFA endpoints when challenged, `/auth/refresh`, and `/auth/me`. The profile from `/auth/me` decides the protected route group. Customer, technician, and super admin are supported. Other roles see an access denied message. API access remains enforced by the backend.

Tracking uses the existing customer jobs response, which exposes technician GPS only when backend tracking is active. The map waits for technician travel and a current GPS location before showing the live technician position.
