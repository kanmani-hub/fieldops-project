const staticConfig = require("./app.json").expo;

module.exports = ({ config }) => {
  const buildProfile = process.env.EAS_BUILD_PROFILE;
  const appEnvironment = (
    process.env.EXPO_PUBLIC_APP_ENV ||
    (buildProfile === "production" ? "production" : buildProfile === "preview" ? "staging" : "development")
  ).trim().toLowerCase();
  const isDevelopment = appEnvironment === "development";
  const projectId = process.env.EXPO_PUBLIC_EAS_PROJECT_ID?.trim();

  return {
    ...staticConfig,
    ...config,
    android: {
      ...staticConfig.android,
      ...config.android,
      usesCleartextTraffic: isDevelopment,
    },
    ios: {
      ...staticConfig.ios,
      ...config.ios,
      infoPlist: {
        ...staticConfig.ios?.infoPlist,
        ...config.ios?.infoPlist,
        NSAppTransportSecurity: isDevelopment
          ? { NSAllowsArbitraryLoads: true, NSAllowsLocalNetworking: true }
          : { NSAllowsArbitraryLoads: false },
      },
    },
    extra: {
      ...staticConfig.extra,
      ...config.extra,
      ...(projectId
        ? { eas: { ...config.extra?.eas, projectId } }
        : {}),
    },
  };
};
