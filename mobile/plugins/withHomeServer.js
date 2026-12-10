const {
  withAndroidManifest,
  withGradleProperties,
  withInfoPlist,
  AndroidConfig,
} = require('expo/config-plugins');

// Server addresses are chosen at runtime, including HTTP LAN/Tailscale hosts.
// Expo Go permits these connections, but release Android manifests and iOS ATS
// Info.plist entries must opt in explicitly.
module.exports = config => {
  config = withAndroidManifest(config, config => {
    const application = AndroidConfig.Manifest.getMainApplicationOrThrow(config.modResults);
    application.$['android:usesCleartextTraffic'] = 'true';
    return config;
  });

  config = withGradleProperties(config, config => {
    AndroidConfig.BuildProperties.updateAndroidBuildProperty(config.modResults, 'android.compileSdkVersion', '36');
    AndroidConfig.BuildProperties.updateAndroidBuildProperty(config.modResults, 'android.targetSdkVersion', '36');
    AndroidConfig.BuildProperties.updateAndroidBuildProperty(config.modResults, 'android.buildToolsVersion', '36.0.0');
    return config;
  });

  config = withInfoPlist(config, config => {
    config.modResults.NSAppTransportSecurity = {
      ...(config.modResults.NSAppTransportSecurity || {}),
      NSAllowsLocalNetworking: true,
      NSAllowsArbitraryLoads: true,
    };
    return config;
  });

  return config;
};

