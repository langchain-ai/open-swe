import { Picker, Text as SwiftText } from "@expo/ui/swift-ui"
import { labelsHidden, pickerStyle, tag } from "@expo/ui/swift-ui/modifiers"
import { router } from "expo-router"

import { VISIBILITY_TITLES, type AgentVisibility } from "@/core/agentService"
import { ComposerPillButton, ComposerPillMenu } from "./ComposerPill"
import { ModelPicker } from "./ModelPicker"
import { useNewAgentDraft } from "./newAgentDraft"

/**
 * What a new thread starts with, under its composer's field as on the
 * dashboard: the repository (picked in a sheet), who can see it, and its model.
 */
export function NewThreadControls() {
  const draft = useNewAgentDraft()
  return (
    <>
      <ComposerPillButton
        title={draft.repo?.split("/").pop() ?? "No Repo"}
        icon={{ systemImage: "folder" }}
        accessibilityLabel="Repository"
        onPress={() => router.push("/repository")}
      />
      <ComposerPillMenu
        title={VISIBILITY_TITLES[draft.visibility]}
        icon={{
          systemImage: draft.visibility === "private" ? "lock" : "person.2",
        }}
        accessibilityLabel="Visibility"
      >
        <Picker
          selection={draft.visibility}
          onSelectionChange={(visibility: AgentVisibility) =>
            draft.set({ visibility })
          }
          modifiers={[pickerStyle("inline"), labelsHidden()]}
        >
          {(Object.keys(VISIBILITY_TITLES) as AgentVisibility[]).map(
            (visibility) => (
              <SwiftText key={visibility} modifiers={[tag(visibility)]}>
                {VISIBILITY_TITLES[visibility]}
              </SwiftText>
            )
          )}
        </Picker>
      </ComposerPillMenu>
      {draft.modelChoices ? (
        <ModelPicker
          choices={draft.modelChoices}
          selected={draft.selectedModel}
          onPick={(id) => draft.pickModel(id)}
        />
      ) : null}
    </>
  )
}
