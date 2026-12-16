/**
 * `plugins/withCatalogImages` copies `assets/catalog` into the native asset
 * catalog, so those images need a new build and a new runtime version.
 *
 * @type {import("expo/fingerprint").Config}
 */
module.exports = {
  extraSources: [
    { type: "dir", filePath: "assets/catalog", reasons: ["iosAssetCatalog"] },
  ],
}
