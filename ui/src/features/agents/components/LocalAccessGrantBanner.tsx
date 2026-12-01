import { useEffect } from "react"
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query"
import { Banner } from "@langchain/macaw-components/Banner"
import { Button } from "@langchain/macaw-components/Button"
import { Icon } from "@langchain/macaw-components/Icon"
import { LaptopRegularIcon } from "@langchain/macaw-components/icons"
import { toast } from "sonner"

type Grant = { folder: string; until: number | null }

const GRANTS_QUERY = "local-access-grants"

/**
 * The folders this thread may act in on this Mac without asking, from the desktop
 * app's own grants, with a way to end them.
 */
export function useLocalAccessGrants(threadId: string) {
  const desktop = window.openSweDesktop
  const queryClient = useQueryClient()
  const grants = useQuery({
    queryKey: [GRANTS_QUERY, threadId],
    queryFn: () =>
      desktop?.localAccessGrants?.(threadId) ?? Promise.resolve<Grant[]>([]),
    enabled: Boolean(desktop?.localAccessGrants),
  })
  // Grants start in a native dialog and end on a timer: the desktop says when they change.
  useEffect(
    () =>
      desktop?.onLocalAccessGrantsChanged?.(
        () =>
          void queryClient.invalidateQueries({
            queryKey: [GRANTS_QUERY, threadId],
          })
      ),
    [desktop, queryClient, threadId]
  )
  const revoke = useMutation({
    mutationFn: () =>
      desktop?.revokeLocalAccessGrants?.(threadId) ?? Promise.resolve(),
    onMutate: () => {
      const previous = queryClient.getQueryData<Grant[]>([
        GRANTS_QUERY,
        threadId,
      ])
      queryClient.setQueryData<Grant[]>([GRANTS_QUERY, threadId], [])
      return { previous }
    },
    onError: (_error, _vars, context) => {
      queryClient.setQueryData([GRANTS_QUERY, threadId], context?.previous)
      toast.error("Could not end local access for this thread.")
    },
  })
  return { grants: grants.data ?? [], revoke }
}

/** Shows active local-access grants for this thread, with revoke and dismiss controls. */
export function LocalAccessGrantBanner({
  threadId,
  grants,
  onRevoke,
}: {
  threadId: string
  grants: Grant[]
  onRevoke: () => void
}) {
  if (!grants.length) return null
  const folders = grants.map((grant) => grant.folder)
  const expiries = grants
    .map((grant) => grant.until)
    .filter((until): until is number => typeof until === "number")
  const until = expiries.length ? new Date(Math.max(...expiries)) : null
  const grantKey = `${threadId}:${grants.map((grant) => `${grant.folder}:${grant.until ?? ""}`).join("\0")}`
  return (
    <div className="mx-auto w-full max-w-3xl shrink-0 px-space-4 pt-space-3 empty:hidden">
      <Banner
        key={grantKey}
        intent="info"
        dismissible
        icon={
          <Icon
            icon={LaptopRegularIcon}
            size="md"
            className="text-icon-brand"
          />
        }
        action={
          <Button
            color="secondary"
            variant="underlined"
            size="md"
            onClick={onRevoke}
          >
            Revoke
          </Button>
        }
      >
        {until
          ? `Until ${until.toLocaleTimeString([], { hour: "numeric", minute: "2-digit" })}, Robin`
          : "Robin"}{" "}
        can list and read files in {folders.join(", ")} on this Mac without
        asking, and run writes, copies, and commands there that its reviewer
        finds routine. Commands can reach the rest of your Mac; credentials and
        anything flagged still ask.
      </Banner>
    </div>
  )
}
