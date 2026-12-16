import type { ExpoConfig } from "expo/config"

const EAS_PROJECT_ID = "6c3738b6-8711-49c9-a29d-998ca0207048"

const config: ExpoConfig = {
  name: "Robin",
  slug: "robin",
  scheme: "robin",
  version: "0.1.0",
  orientation: "portrait",
  icon: "./assets/icon.png",
  userInterfaceStyle: "automatic",
  ios: {
    appleTeamId: "H253X88X9F",
    bundleIdentifier: "com.langchain.robin",
    buildNumber: Date.now().toString(),
    supportsTablet: false,
    icon: "./assets/icon.icon",
    infoPlist: {
      NSAppTransportSecurity: { NSAllowsLocalNetworking: true },
      LSApplicationCategoryType: "public.app-category.developer-tools",
      ITSAppUsesNonExemptEncryption: false,
    },
  },
  plugins: [
    "expo-router",
    "expo-secure-store",
    "expo-web-browser",
    "expo-image",
    "react-native-nitro-fetch",
    "./plugins/withCatalogImages",
  ],
  experiments: { typedRoutes: true },
  runtimeVersion: { policy: "fingerprint" },
  updates: { url: `https://u.expo.dev/${EAS_PROJECT_ID}` },
  extra: {
    eas: {
      projectId: EAS_PROJECT_ID,
    },
  },
}

export default config
