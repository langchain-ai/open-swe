import { Button } from "@langchain/macaw-components/Button"
import {
  ArrowLeftIcon,
  ArticleRegularIcon,
  GearRegularIcon,
  InfoRegularIcon,
  SlidersHorizontalRegularIcon,
} from "@langchain/macaw-components/icons"
import type { IconComponent } from "@langchain/macaw-components/Icon"
import { ChartBarIcon } from "@phosphor-icons/react/dist/ssr/ChartBar"
import { FileTextIcon } from "@phosphor-icons/react/dist/ssr/FileText"
import { FlaskIcon } from "@phosphor-icons/react/dist/ssr/Flask"
import { GitBranchIcon } from "@phosphor-icons/react/dist/ssr/GitBranch"
import { GitPullRequestIcon } from "@phosphor-icons/react/dist/ssr/GitPullRequest"
import { KeyboardIcon } from "@phosphor-icons/react/dist/ssr/Keyboard"
import { LinkIcon } from "@phosphor-icons/react/dist/ssr/Link"
import { ListBulletsIcon } from "@phosphor-icons/react/dist/ssr/ListBullets"
import { PaintBrushIcon } from "@phosphor-icons/react/dist/ssr/PaintBrush"
import { PulseIcon } from "@phosphor-icons/react/dist/ssr/Pulse"
import { PuzzlePieceIcon } from "@phosphor-icons/react/dist/ssr/PuzzlePiece"
import { SparkleIcon } from "@phosphor-icons/react/dist/ssr/Sparkle"
import { UsersIcon } from "@phosphor-icons/react/dist/ssr/Users"
import { Link, useRouterState } from "@tanstack/react-router"
import { Fragment } from "react"

import type { SessionUser } from "@/lib/api"
import { SidebarUserMenu } from "@/components/SidebarUserMenu"
import { SidebarFooter } from "@/components/SidebarFooter"
import {
  SidebarCollapseButton,
  SidebarFrame,
  useSidebarLayout,
} from "@/components/sidebar-layout"
import { cn } from "@/lib/utils"
import { useContextReturn } from "@/lib/contextNavigation"
import { useIsHydrated } from "@/lib/hydration"

interface NavItem {
  to: string
  label: string
  icon: IconComponent
  requiresShortcutEditor?: boolean
  /** Child pages that also highlight this item. */
  childPrefix?: string
}

interface NavGroup {
  heading: string
  adminOnly?: boolean
  items: Array<NavItem>
}

const NAV: Array<NavGroup> = [
  {
    heading: "Personal",
    items: [
      { to: "/my-settings", label: "General", icon: GearRegularIcon },
      {
        to: "/my-settings/keyboard-shortcuts",
        label: "Keyboard Shortcuts",
        icon: KeyboardIcon,
        requiresShortcutEditor: true,
      },
      { to: "/my-settings/agent", label: "Agent", icon: SparkleIcon },
      { to: "/my-settings/git", label: "Git", icon: GitBranchIcon },
      {
        to: "/my-settings/instructions",
        label: "Instructions",
        icon: ArticleRegularIcon,
      },
      {
        to: "/my-settings/connections",
        label: "Connections",
        icon: LinkIcon,
      },
      {
        to: "/my-settings/plugins",
        label: "Apps",
        icon: PuzzlePieceIcon,
      },
      {
        to: "/my-settings/feature-flags",
        label: "Feature flags",
        icon: FlaskIcon,
      },
    ],
  },
  {
    heading: "Robin",
    items: [
      {
        to: "/review",
        label: "Code Review",
        icon: GitPullRequestIcon,
        childPrefix: "/review/repositories/",
      },
      { to: "/review/styles", label: "Review Styles", icon: PaintBrushIcon },
      {
        to: "/agents/instructions",
        label: "Repository Instructions",
        icon: FileTextIcon,
      },
      { to: "/usage", label: "Usage", icon: ChartBarIcon },
    ],
  },
  {
    heading: "Administration",
    adminOnly: true,
    items: [
      { to: "/admin", label: "Defaults", icon: SlidersHorizontalRegularIcon },
      {
        to: "/admin/integrations",
        label: "Integrations",
        icon: PuzzlePieceIcon,
      },
      { to: "/admin/operations", label: "Operations", icon: PulseIcon },
      {
        to: "/admin/audit-logs",
        label: "Audit Logs",
        icon: ArticleRegularIcon,
      },
      { to: "/admin/event-log", label: "Event Log", icon: ListBulletsIcon },
      { to: "/admin/users", label: "Users", icon: UsersIcon },
    ],
  },
  {
    heading: "Help",
    items: [
      {
        to: "/my-settings/about",
        label: "About",
        icon: InfoRegularIcon,
      },
    ],
  },
]

function isActive(item: NavItem, pathname: string): boolean {
  if (pathname === item.to) return true
  return !!item.childPrefix && pathname.startsWith(item.childPrefix)
}

const LINK_CLASS =
  "flex items-center gap-space-3 rounded-md px-space-2 py-space-1 text-xs/relaxed text-secondary transition-colors hover:bg-sidebar-row-hover hover:text-primary"

const ACTIVE_LINK_PROPS = {
  className: "bg-sidebar-row-hover text-primary font-medium",
}

export function AppSidebar({ user }: { user: SessionUser }) {
  const layout = useSidebarLayout()
  const settings = useContextReturn("settings")
  const pathname = useRouterState({ select: (s) => s.location.pathname })
  const hasShortcutEditor =
    useIsHydrated() && Boolean(window.openSweDesktop?.getKeyboardShortcuts)
  const isDesktop =
    typeof window !== "undefined" && Boolean(window.openSweDesktop)

  return (
    <SidebarFrame
      {...layout}
      historyControls={false}
      className="agents-ui border-r border-default bg-surface-level-2 text-primary"
    >
      <div
        className={cn(
          "flex items-center justify-between px-space-4 pb-space-4",
          isDesktop ? "pt-13" : "pt-space-4"
        )}
      >
        <Button
          size="sm"
          color="secondary"
          variant="plain"
          leftDecorator={ArrowLeftIcon}
          aria-label="Back to app"
          className="-mx-space-2 border-0"
          onClick={() => {
            layout.closeOnMobile()
            settings.returnToOrigin()
          }}
        >
          Back to app
        </Button>
        <SidebarCollapseButton onToggle={layout.toggle} />
      </div>

      <nav className="flex flex-1 flex-col gap-space-5 overflow-y-auto px-space-2">
        {NAV.filter((group) => !group.adminOnly || user.is_admin).map(
          (group) => (
            <div key={group.heading} className="flex flex-col gap-0.5">
              <span className="px-space-2 pb-space-1 text-xs font-medium text-quaternary">
                {group.heading}
              </span>
              {group.items
                .filter(
                  (item) => !item.requiresShortcutEditor || hasShortcutEditor
                )
                .map((item) => {
                  const Icon = item.icon
                  return (
                    <Fragment key={item.to}>
                      <Link
                        to={item.to}
                        onClick={layout.closeOnMobile}
                        className={cn(
                          LINK_CLASS,
                          isActive(item, pathname) &&
                            ACTIVE_LINK_PROPS.className
                        )}
                      >
                        <Icon size={16} weight="regular" />
                        <span>{item.label}</span>
                      </Link>
                    </Fragment>
                  )
                })}
            </div>
          )
        )}
      </nav>

      <SidebarFooter
        user={user}
        onNavigate={layout.closeOnMobile}
        account={<SidebarUserMenu user={user} />}
      />
    </SidebarFrame>
  )
}
