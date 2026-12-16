const fs = require("node:fs")
const path = require("node:path")
const { withDangerousMod } = require("expo/config-plugins")

/**
 * Copies the image sets in `assets/catalog` into the app's asset catalog, for
 * native views that can only load images by name, such as menu headings.
 *
 * @type {import("expo/config-plugins").ConfigPlugin}
 */
module.exports = (config) =>
  withDangerousMod(config, [
    "ios",
    (iosConfig) => {
      const { projectRoot, platformProjectRoot, projectName } =
        iosConfig.modRequest
      const source = path.join(projectRoot, "assets", "catalog")
      const catalog = path.join(
        platformProjectRoot,
        projectName ?? "",
        "Images.xcassets"
      )
      for (const set of fs.readdirSync(source))
        fs.cpSync(path.join(source, set), path.join(catalog, set), {
          recursive: true,
        })
      return iosConfig
    },
  ])
