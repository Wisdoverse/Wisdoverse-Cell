"use client";

import { Fragment } from "react";
import { usePathname } from "next/navigation";
import Link from "next/link";
import { useTheme } from "next-themes";
import { useSession, signOut } from "next-auth/react";
import { useLocale, useTranslations } from "next-intl";
import useSWR from "swr";
import { Sun, Moon, LogOut, User, Bell } from "lucide-react";
import { Button } from "@/shared/ui/button";
import { Separator } from "@/shared/ui/separator";
import { SidebarTrigger } from "@/shared/ui/sidebar";
import { Avatar, AvatarFallback } from "@/shared/ui/avatar";
import {
  Breadcrumb,
  BreadcrumbItem,
  BreadcrumbLink,
  BreadcrumbList,
  BreadcrumbPage,
  BreadcrumbSeparator,
} from "@/shared/ui/breadcrumb";
import {
  DropdownMenu,
  DropdownMenuContent,
  DropdownMenuItem,
  DropdownMenuLabel,
  DropdownMenuSeparator,
  DropdownMenuTrigger,
} from "@/shared/ui/dropdown-menu";
import { listControlPlaneApprovals } from "@/entities/control-plane";
import { LocaleSwitcher } from "./locale-switcher";

const segmentNavKeys: Record<string, string> = {
  home: "home",
  activity: "activityFeed",
  workflows: "workflows",
  approvals: "approvals",
  agents: "fleetOverview",
  analytics: "analytics",
  cost: "costUsage",
  dashboard: "dashboard",
  requirements: "requirements",
  ingest: "ingest",
  questions: "questions",
  monitor: "monitor",
  messages: "messages",
  settings: "settings",
};

export function TopBar() {
  const { theme, setTheme } = useTheme();
  const { data: session } = useSession();
  const t = useTranslations("auth");
  const tc = useTranslations("common");
  const tn = useTranslations("nav");
  const locale = useLocale();
  const pathname = usePathname();
  const { data: pendingApprovals } = useSWR(
    ["topbar-pending-approvals"],
    () => listControlPlaneApprovals({ status: "pending", limit: 50 }),
    { refreshInterval: 15000 },
  );

  const userName = session?.user?.name || "";
  const userInitial = userName.charAt(0).toUpperCase() || "U";

  // Derive breadcrumb segments from pathname, excluding the locale prefix
  const segments = pathname.split("/").filter(Boolean);
  const pathSegments = segments.slice(1); // remove locale segment

  const hasNotifications = (pendingApprovals?.approvals.length ?? 0) > 0;

  return (
    <header className="flex h-14 items-center gap-1 border-b px-2 sm:gap-2 sm:px-4">
      <SidebarTrigger />
      <Separator orientation="vertical" className="h-5 sm:mx-1" />

      {pathSegments.length > 0 && (
        <Breadcrumb className="min-w-0">
          <BreadcrumbList className="flex-nowrap">
            {pathSegments.map((segment, index) => {
              const navKey = segmentNavKeys[segment];
              const label = navKey ? tn(navKey) : segment;
              const href = `/${locale}/${pathSegments.slice(0, index + 1).join("/")}`;
              const isLast = index === pathSegments.length - 1;

              return isLast ? (
                <BreadcrumbItem key={`${segment}-${index}`} className="min-w-0">
                  <BreadcrumbPage className="truncate">{label}</BreadcrumbPage>
                </BreadcrumbItem>
              ) : (
                <Fragment key={`${segment}-${index}`}>
                  <BreadcrumbItem className="min-w-0">
                    <BreadcrumbLink asChild className="truncate">
                      <Link href={href}>{label}</Link>
                    </BreadcrumbLink>
                  </BreadcrumbItem>
                  <BreadcrumbSeparator />
                </Fragment>
              );
            })}
          </BreadcrumbList>
        </Breadcrumb>
      )}

      <div className="flex-1" />

      <Button variant="ghost" size="icon" className="relative">
        <Bell className="size-4" />
        {hasNotifications && (
          <span className="absolute -top-0.5 -right-0.5 h-2 w-2 rounded-full bg-red-500" />
        )}
        <span className="sr-only">Notifications</span>
      </Button>

      <LocaleSwitcher />
      <Button
        variant="ghost"
        size="icon"
        onClick={() => setTheme(theme === "dark" ? "light" : "dark")}
      >
        <Sun className="size-4 rotate-0 scale-100 transition-all dark:-rotate-90 dark:scale-0" />
        <Moon className="absolute size-4 rotate-90 scale-0 transition-all dark:rotate-0 dark:scale-100" />
        <span className="sr-only">{tc("toggleTheme")}</span>
      </Button>
      {session?.user && (
        <DropdownMenu>
          <DropdownMenuTrigger asChild>
            <Button variant="ghost" size="icon" className="rounded-full">
              <Avatar size="sm">
                <AvatarFallback>{userInitial}</AvatarFallback>
              </Avatar>
            </Button>
          </DropdownMenuTrigger>
          <DropdownMenuContent align="end" className="w-48">
            <DropdownMenuLabel className="flex items-center gap-2">
              <User className="size-4" />
              <span>{userName}</span>
            </DropdownMenuLabel>
            <DropdownMenuSeparator />
            <DropdownMenuItem
              onClick={() => signOut({ callbackUrl: `/${locale}/login` })}
            >
              <LogOut className="mr-2 size-4" />
              {t("logout")}
            </DropdownMenuItem>
          </DropdownMenuContent>
        </DropdownMenu>
      )}
    </header>
  );
}
