"use client";

import * as React from "react";

import { baseUrl } from "../../api/baseUrl";
import { cn } from "@/lib/utils";
import { Input } from "@/components/ui/input";
import { Button } from "@/components/ui/button";
import ActivityIndicator from "@/components/indicators/activity-indicator";
import axios, { AxiosError } from "axios";
import {
  Form,
  FormControl,
  FormField,
  FormItem,
  FormLabel,
  FormMessage,
} from "@/components/ui/form";
import { useForm } from "react-hook-form";
import { zodResolver } from "@hookform/resolvers/zod";
import { z } from "zod";
import { AuthContext } from "@/context/auth-context";
import { useTranslation } from "react-i18next";
import useSWR from "swr";
import { LuCircleAlert, LuExternalLink } from "react-icons/lu";
import { useDocDomain } from "@/hooks/use-doc-domain";
import { Card, CardContent } from "@/components/ui/card";

interface UserAuthFormProps extends React.HTMLAttributes<HTMLDivElement> {}

export function UserAuthForm({ className, ...props }: UserAuthFormProps) {
  const { t } = useTranslation(["components/auth", "common"]);
  const { getLocaleDocUrl } = useDocDomain();
  const [isLoading, setIsLoading] = React.useState<boolean>(false);
  // persistent inline error for a failed login (H08); replaces the toast that
  // covered the brand block
  const [loginError, setLoginError] = React.useState<string>();
  const { login } = React.useContext(AuthContext);

  // need to use local fetcher because useSWR default fetcher is not set up in this context
  const fetcher = (path: string) => axios.get(path).then((res) => res.data);
  const { data } = useSWR("/auth/first_time_login", fetcher);
  const showFirstTimeLink = data?.admin_first_time_login === true;

  const formSchema = z.object({
    user: z.string().min(1, t("form.errors.usernameRequired")),
    password: z.string().min(1, t("form.errors.passwordRequired")),
  });

  const form = useForm<z.infer<typeof formSchema>>({
    resolver: zodResolver(formSchema),
    mode: "onChange",
    defaultValues: { user: "", password: "" },
  });

  const onSubmit = async (values: z.infer<typeof formSchema>) => {
    setIsLoading(true);
    setLoginError(undefined);
    try {
      await axios.post(
        "/login",
        {
          user: values.user,
          password: values.password,
        },
        {
          headers: { "X-CSRF-TOKEN": 1 },
        },
      );
      const profileRes = await axios.get("/profile", { withCredentials: true });
      login({
        username: profileRes.data.username,
        role: profileRes.data.role || "viewer",
      });
      window.location.href = baseUrl;
    } catch (error) {
      if (axios.isAxiosError(error)) {
        const err = error as AxiosError;
        if (err.response?.status === 429) {
          setLoginError(t("form.errors.rateLimit"));
        } else if (err.response?.status === 401) {
          setLoginError(t("form.errors.invalidCredentials"));
        } else {
          setLoginError(t("form.errors.unknownError"));
        }
      } else {
        setLoginError(t("form.errors.webUnknownError"));
      }

      setIsLoading(false);
    }
  };

  return (
    <div className={cn("grid gap-6", className)} {...props}>
      <Form {...form}>
        <form onSubmit={form.handleSubmit(onSubmit)} className="space-y-4">
          <FormField
            name="user"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="font-mono text-xs font-semibold uppercase tracking-[0.08em] text-muted-foreground">
                  {t("form.user")}
                </FormLabel>
                <FormControl>
                  <Input
                    className="w-full dark:[color-scheme:dark]"
                    autoFocus
                    autoCapitalize="off"
                    autoComplete="username"
                    autoCorrect="off"
                    spellCheck="false"
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          <FormField
            name="password"
            render={({ field }) => (
              <FormItem>
                <FormLabel className="font-mono text-xs font-semibold uppercase tracking-[0.08em] text-muted-foreground">
                  {t("form.password")}
                </FormLabel>
                <FormControl>
                  <Input
                    className="w-full dark:[color-scheme:dark]"
                    type="password"
                    autoComplete="current-password"
                    {...field}
                  />
                </FormControl>
                <FormMessage />
              </FormItem>
            )}
          />
          {loginError && (
            <p
              role="alert"
              className="flex items-start gap-1.5 border border-destructive/60 bg-destructive/10 px-3 py-2 text-sm font-medium text-destructive"
            >
              <LuCircleAlert className="size-4 shrink-0" aria-hidden="true" />
              <span>
                <span className="block font-semibold">
                  {t("form.errors.loginFailed")}
                </span>
                {loginError}
              </span>
            </p>
          )}
          <div className="flex flex-row gap-2 pt-3">
            <Button
              variant="secondary"
              size="lg"
              disabled={isLoading}
              className="flex flex-1 [--hf-cut:var(--chamfer-md)]"
              aria-label={t("form.login")}
            >
              {isLoading && <ActivityIndicator className="mr-2 h-4 w-4" />}
              {t("form.login")}
            </Button>
          </div>
        </form>
      </Form>
      {showFirstTimeLink && (
        <Card className="p-3 text-center text-sm">
          <CardContent className="p-2">
            <p className="mb-2 text-primary-variant">
              {t("form.firstTimeLogin")}
            </p>
            <a
              href={getLocaleDocUrl("configuration/authentication#onboarding")}
              target="_blank"
              rel="noopener noreferrer"
              className="inline-flex items-center text-primary"
            >
              {t("readTheDocumentation", { ns: "common" })}
              <LuExternalLink className="ml-2 size-3" />
            </a>
          </CardContent>
        </Card>
      )}
    </div>
  );
}
