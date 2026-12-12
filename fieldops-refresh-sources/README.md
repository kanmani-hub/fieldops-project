# FieldOps Customer mobile app

This is the customer-only Expo app. The unified `fo` app contains customer, technician, and super-admin modules; this app provides the dedicated customer experience.

## Configure and run

Copy `.env.example` to `.env`, set `EXPO_PUBLIC_API_BASE_URL` to an API address reachable from the device, then run `npm install` and `npm run start` from this folder. Use `http://10.0.2.2:8000` on an Android emulator, `http://localhost:8000` on the iOS simulator, or your development computer's LAN IP on a physical phone. Staging and production must use HTTPS.

## Android and iOS builds

The Expo app configuration defines the application IDs, customer deep-link scheme, location purpose text, adaptive icon, and splash screen. Generate native projects with `npm run prebuild:android`, `npm run prebuild:ios`, or `npm run prebuild:all`. Local iOS project generation and Xcode builds require macOS; the EAS cloud build works from Windows.

Create or attach this app to its own Expo EAS project with `npx eas-cli@latest init`. Add `EXPO_PUBLIC_API_BASE_URL` and any map client key to each EAS environment (development, preview, production). Then run from this folder:

- Android development APK: `npx eas-cli@latest build --platform android --profile development`
- iOS simulator build: `npx eas-cli@latest build --platform ios --profile development`
- Android and iOS internal preview: `npx eas-cli@latest build --platform all --profile preview`
- Store builds: `npx eas-cli@latest build --platform all --profile production`

An Apple Developer account and distribution signing credentials are required for an iOS device or App Store build. EAS prompts to create/manage those credentials when needed.

The native scheme is `fieldopscustomer://`; Expo Router maps incoming app links to the matching customer route. Customer passwords and tokens remain in the native secure session store.
