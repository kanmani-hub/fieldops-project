const appJson = require("./app.json");

module.exports = ({ config }) => {
  const appEnvironment = (
    process.env.EXPO_PUBLIC_APP_ENV || "development"
  ).trim().toLowerCase();
  const easBuildProfile = process.env.EAS_BUILD_PROFILE;
  const easProjectId = process.env.EXPO_PUBLIC_EAS_PROJECT_ID?.trim();
  const isDevelopment = easBuildProfile
    ? easBuildProfile === "development"
    : appEnvironment === "development";

  return {
    ...appJson.expo,
    ...config,
    android: {
      ...appJson.expo.android,
      ...config.android,
      // Permit a local HTTP API during development; production remains HTTPS-only.
      usesCleartextTraffic: isDevelopment,
    },
    extra: {
      ...appJson.expo.extra,
      ...config.extra,
      ...(easProjectId
        ? { eas: { ...config.extra?.eas, projectId: easProjectId } }
        : {}),
    },
  };
};
