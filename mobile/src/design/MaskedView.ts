import RNMaskedView from "@react-native-masked-view/masked-view"
import type { ComponentType, ReactElement } from "react"
import type { ViewProps } from "react-native"

/**
 * Shows its children through the opaque parts of `maskElement`. The package
 * types it as a class against older React typings, which JSX no longer
 * accepts; these are the props it documents.
 */
export const MaskedView = RNMaskedView as unknown as ComponentType<
  ViewProps & { maskElement: ReactElement }
>
