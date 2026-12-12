"use client";

import { zodResolver } from "@hookform/resolvers/zod";
import { useMutation, useQueryClient } from "@tanstack/react-query";
import { CheckCircle2, CircleDashed, Loader2, Pin, PinOff, RefreshCw, Trash2 } from "lucide-react";
import { useState } from "react";
import { Controller, useForm, useWatch } from "react-hook-form";
import { toast } from "sonner";
import { z } from "zod";

import { SettingGroup, SettingRow } from "@/components/settings/setting-row";
import {
  AlertDialog,
  AlertDialogAction,
  AlertDialogCancel,
  AlertDialogContent,
  AlertDialogDescription,
  AlertDialogFooter,
  AlertDialogHeader,
  AlertDialogTitle,
} from "@/components/ui/alert-dialog";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import {
  Select,
  SelectContent,
  SelectGroup,
  SelectItem,
  SelectLabel,
  SelectSeparator,
  SelectTrigger,
  SelectValue,
} from "@/components/ui/select";
import { keys, useLlmKeys, useLlmSession, useProviders } from "@/hooks/queries";
import {
  addLlmKey,
  ApiError,
  deleteLlmKey,
  errorMessage,
  listModels,
  selectLlmKey,
  testLlm,
  type LlmConfig,
  type LlmKey,
  type LlmKeyKind,
  type ModelEntry,
  type ProviderId,
} from "@/lib/api";
import { loadPins, splitPinned, togglePin } from "@/lib/model-pins";
import { forgetTabKey, rememberTabKey, setTabActive } from "@/lib/session";

const MANUAL = "__manual__";
const PROVIDER_IDS = ["gemini", "anthropic", "openai", "openrouter", "openai_compatible"] as const;
const FIELD = "w-64";
const NAME_MAX = 40;

const schema = z
  .object({
    name: z.string().trim().max(NAME_MAX, `Use at most ${NAME_MAX} characters.`),
    provider: z.enum(PROVIDER_IDS),
    base_url: z.string().trim(),
    api_key: z.string().trim().min(1, "Paste your API key."),
    model_choice: z.string(),
    manual_model: z.string().trim(),
  })
  .superRefine((value, ctx) => {
    if (value.provider === "openai_compatible" && !/^https?:\/\/\S+$/.test(value.base_url)) {
      ctx.addIssue({
        code: "custom",
        path: ["base_url"],
        message: "Enter the base URL, e.g. http://127.0.0.1:1234/v1",
      });
    }
    const model =
      value.model_choice === MANUAL || !value.model_choice
        ? value.manual_model
        : value.model_choice;
    if (!model)
      ctx.addIssue({
        code: "custom",
        path: ["manual_model"],
        message: "Choose or type a model id.",
      });
  });
type FormValues = z.infer<typeof schema>;

function toConfig(values: FormValues): LlmConfig {
  const model =
    values.model_choice && values.model_choice !== MANUAL
      ? values.model_choice
      : values.manual_model;
  return {
    provider: values.provider,
    model,
    api_key: values.api_key,
    base_url: values.provider === "openai_compatible" ? values.base_url : null,
  };
}

/** Pin toggle inside a model row; it never selects the row (D-053). */
function PinButton({
  pinned,
  modelId,
  onToggle,
}: {
  pinned: boolean;
  modelId: string;
  onToggle: () => void;
}) {
  return (
    <button
      type="button"
      aria-label={pinned ? `Unpin ${modelId}` : `Pin ${modelId}`}
      title={pinned ? "Unpin" : "Pin to the top"}
      className={
        "hover:bg-muted hover:text-foreground ml-auto flex size-6 shrink-0 items-center justify-center rounded " +
        (pinned ? "text-foreground" : "text-muted-foreground")
      }
      // The row selects on pointer up (mouse) or click (touch): stop both at the button.
      onPointerDown={(event) => event.stopPropagation()}
      onPointerUp={(event) => event.stopPropagation()}
      onClick={(event) => {
        event.preventDefault();
        event.stopPropagation();
        onToggle();
      }}
    >
      {pinned ? (
        <PinOff className="size-3.5" aria-hidden />
      ) : (
        <Pin className="size-3.5" aria-hidden />
      )}
    </button>
  );
}

function FieldError({ message }: { message?: string }) {
  if (!message) return null;
  return (
    <p className="text-destructive -mt-1 pb-2 text-right text-xs" role="alert">
      {message}
    </p>
  );
}

/** Asks before a key is deleted: a saved key must be pasted again to come back. */
function DeleteKeyDialog({
  target,
  open,
  pending,
  onConfirm,
  onClose,
}: {
  // Kept after closing so the text does not change while the dialog fades out.
  target: LlmKey | null;
  open: boolean;
  pending: boolean;
  onConfirm: (key: LlmKey) => void;
  onClose: () => void;
}) {
  return (
    <AlertDialog open={open} onOpenChange={(next) => !next && onClose()}>
      <AlertDialogContent>
        <AlertDialogHeader>
          <AlertDialogTitle>Delete this key?</AlertDialogTitle>
          <AlertDialogDescription>
            “{target?.name}”{" "}
            {target?.kind === "saved"
              ? "is removed from this PC. To use it again, paste the key again."
              : "is forgotten now instead of when Kliprix stops."}
            {target?.in_use && " It's the key in use, so no key is used until you choose another."}
          </AlertDialogDescription>
        </AlertDialogHeader>
        <AlertDialogFooter>
          <AlertDialogCancel>Cancel</AlertDialogCancel>
          <AlertDialogAction
            variant="destructive"
            disabled={pending}
            onClick={(event) => {
              event.preventDefault();
              if (target) onConfirm(target);
            }}
          >
            {pending ? "Deleting…" : "Delete"}
          </AlertDialogAction>
        </AlertDialogFooter>
      </AlertDialogContent>
    </AlertDialog>
  );
}

/** Provider, key and model for the user's own LLM (D-053, compact layout D-067); several keys
 * and the one in use (D-084). */
export function ApiPane() {
  const client = useQueryClient();
  const providers = useProviders();
  const session = useLlmSession();
  const keyList = useLlmKeys();
  const [models, setModels] = useState<ModelEntry[] | null>(null);
  const [pins, setPins] = useState<string[]>([]);
  const [deleting, setDeleting] = useState<LlmKey | null>(null);
  const [confirmOpen, setConfirmOpen] = useState(false);
  const form = useForm<FormValues>({
    resolver: zodResolver(schema),
    defaultValues: {
      name: "",
      provider: "gemini",
      base_url: "",
      api_key: "",
      model_choice: "",
      manual_model: "",
    },
  });
  const provider = useWatch({ control: form.control, name: "provider" });
  const modelChoice = useWatch({ control: form.control, name: "model_choice" });
  const apiKey = useWatch({ control: form.control, name: "api_key" });
  const needsBaseUrl = provider === "openai_compatible";

  const load = useMutation({
    mutationFn: () => {
      const { provider: id, api_key, base_url } = form.getValues();
      return listModels(id, api_key.trim(), id === "openai_compatible" ? base_url.trim() : null);
    },
    onSuccess: (result) => {
      setPins(loadPins(form.getValues("provider")));
      setModels(result.models);
      if (result.models.length === 0) form.setValue("model_choice", MANUAL);
    },
    onError: () => {
      setModels([]);
      form.setValue("model_choice", MANUAL);
    },
  });
  const test = useMutation({ mutationFn: (values: FormValues) => testLlm(toConfig(values)) });
  const refresh = () => {
    void client.invalidateQueries({ queryKey: keys.llmKeys });
    void client.invalidateQueries({ queryKey: keys.llmSession });
  };
  // Adding a key never removes another one, and the new key is used right away (D-084).
  // "Save for this session": backend memory plus this tab; "Save": encrypted on this PC.
  const add = useMutation({
    mutationFn: async ({ values, kind }: { values: FormValues; kind: LlmKeyKind }) => {
      const config = toConfig(values);
      const id = kind === "session" ? crypto.randomUUID() : undefined;
      const added = await addLlmKey(config, { kind, name: values.name, id });
      return { added, config };
    },
    onSuccess: ({ added, config }) => {
      if (added.kind === "session") {
        rememberTabKey({ ...config, id: added.id, name: added.name }, true);
      } else {
        setTabActive(null);
      }
      refresh();
      form.setValue("api_key", "");
      form.setValue("name", "");
      toast.success(
        added.kind === "saved"
          ? `“${added.name}” saved on this PC and in use`
          : `“${added.name}” added for this session and in use`,
      );
    },
    onError: (error) => toast.error(errorMessage(error)),
  });
  const select = useMutation({
    mutationFn: (key: LlmKey) => selectLlmKey(key.id),
    onSuccess: (key) => {
      setTabActive(key.kind === "session" ? key.id : null);
      refresh();
      toast.success(`Using “${key.name}”`);
    },
    onError: (error) => {
      toast.error(errorMessage(error));
      refresh();
    },
  });
  const remove = useMutation({
    mutationFn: async (key: LlmKey) => {
      // Forget it in this tab first, so a restore running meanwhile cannot add it back.
      if (key.kind === "session") forgetTabKey(key.id);
      try {
        await deleteLlmKey(key.id);
      } catch (error) {
        // Already gone (for example after a restart): forgetting it here is enough.
        if (!(error instanceof ApiError && error.code === "NOT_FOUND")) throw error;
      }
      return key;
    },
    onSuccess: (key) => {
      setConfirmOpen(false);
      refresh();
      toast.success(`“${key.name}” deleted`);
    },
    onError: (error) => toast.error(errorMessage(error)),
  });

  const pinToggle = (modelId: string) => setPins(togglePin(provider, modelId));
  const { pinned, others } = splitPinned(models ?? [], pins);
  const choicePinned = pins.includes(modelChoice);
  const adding = add.isPending;
  const errors = form.formState.errors;
  const providerLabel = (id: ProviderId | null | undefined) =>
    providers.data?.find((item) => item.id === id)?.label ?? id ?? "";
  // The provider's name only when the key's own name is something else.
  const keyHint = (key: LlmKey) => (
    <>
      {key.name !== providerLabel(key.provider) && `${providerLabel(key.provider)} · `}
      <span className="font-mono">{key.model}</span>
      {key.kind === "saved" ? " · Saved on this PC" : " · This session only"}
    </>
  );
  const status = session.data;
  const savedKeys = keyList.data?.keys ?? [];
  const inUse = savedKeys.find((key) => key.in_use) ?? null;
  const manual = modelChoice === MANUAL || (models !== null && models.length === 0);

  return (
    <div className="flex flex-col gap-6">
      <p className="text-muted-foreground text-sm">
        Your own AI model picks the moments and writes the titles. Add as many keys as you like and
        choose the one to use.
      </p>

      <SettingGroup title="Status">
        <SettingRow
          label={
            <span className="flex items-center gap-2">
              {status?.configured ? (
                <CheckCircle2 className="size-4 text-emerald-500" aria-hidden />
              ) : (
                <CircleDashed className="text-muted-foreground size-4" aria-hidden />
              )}
              {session.isPending ? "Checking…" : status?.configured ? "Connected" : "Not set up"}
            </span>
          }
          hint={
            session.isError ? (
              <span className="text-destructive">{errorMessage(session.error)}</span>
            ) : status?.configured ? (
              inUse ? (
                <>
                  Using {inUse.name} · {keyHint(inUse)}
                </>
              ) : (
                <>
                  {providerLabel(status.provider)} ·{" "}
                  <span className="font-mono">{status.model}</span>
                </>
              )
            ) : savedKeys.length > 0 ? (
              "Choose a key to use below."
            ) : undefined
          }
        />
      </SettingGroup>

      <SettingGroup title="Your keys">
        {keyList.isPending ? (
          <p className="text-muted-foreground py-3 text-sm">Loading…</p>
        ) : keyList.isError ? (
          <p className="text-destructive py-3 text-sm" role="alert">
            {errorMessage(keyList.error)}
          </p>
        ) : savedKeys.length === 0 ? (
          <p className="text-muted-foreground py-3 text-sm">No keys yet. Add one below.</p>
        ) : (
          savedKeys.map((key) => (
            <SettingRow
              key={key.id}
              label={
                <span className="flex min-w-0 items-center gap-2">
                  <span className="truncate">{key.name}</span>
                  {key.in_use && (
                    <Badge variant="secondary">
                      <CheckCircle2 className="text-emerald-500" aria-hidden />
                      In use
                    </Badge>
                  )}
                </span>
              }
              hint={keyHint(key)}
            >
              {!key.in_use && (
                <Button
                  variant="outline"
                  size="sm"
                  disabled={select.isPending}
                  onClick={() => select.mutate(key)}
                >
                  Use
                </Button>
              )}
              <Button
                variant="ghost"
                size="icon-sm"
                aria-label={`Delete ${key.name}`}
                title="Delete"
                className="text-muted-foreground hover:text-destructive"
                onClick={() => {
                  setDeleting(key);
                  setConfirmOpen(true);
                }}
              >
                <Trash2 aria-hidden />
              </Button>
            </SettingRow>
          ))
        )}
      </SettingGroup>

      <form
        className="flex flex-col gap-6"
        onSubmit={form.handleSubmit((values) => add.mutate({ values, kind: "session" }))}
        noValidate
      >
        <SettingGroup title="Add a key">
          <SettingRow label="Name" htmlFor="key_name" hint="Optional, to tell your keys apart">
            <Input
              id="key_name"
              autoComplete="off"
              placeholder="e.g. Personal"
              maxLength={NAME_MAX}
              className={FIELD}
              {...form.register("name")}
            />
          </SettingRow>
          <FieldError message={errors.name?.message} />

          <SettingRow label="Provider" htmlFor="provider">
            <Controller
              control={form.control}
              name="provider"
              render={({ field }) => (
                <Select
                  value={field.value}
                  onValueChange={(value) => {
                    field.onChange(value);
                    setModels(null);
                    setPins([]);
                    form.setValue("model_choice", "");
                  }}
                >
                  <SelectTrigger id="provider" className={FIELD}>
                    <SelectValue />
                  </SelectTrigger>
                  <SelectContent>
                    {(providers.data ?? []).map((item) => (
                      <SelectItem key={item.id} value={item.id}>
                        {item.label}
                      </SelectItem>
                    ))}
                  </SelectContent>
                </Select>
              )}
            />
          </SettingRow>
          {providers.isError && <FieldError message={errorMessage(providers.error)} />}

          {needsBaseUrl && (
            <>
              <SettingRow label="Base URL" htmlFor="base_url">
                <Input
                  id="base_url"
                  className={`${FIELD} font-mono`}
                  placeholder="http://127.0.0.1:1234/v1"
                  {...form.register("base_url")}
                />
              </SettingRow>
              <FieldError message={errors.base_url?.message} />
            </>
          )}

          <SettingRow label="API key" htmlFor="api_key">
            <Input
              id="api_key"
              type="password"
              autoComplete="off"
              placeholder="Paste key"
              className={FIELD}
              {...form.register("api_key")}
            />
          </SettingRow>
          <FieldError message={errors.api_key?.message} />

          <SettingRow
            label="Model"
            htmlFor="model"
            hint={
              load.isError ? (
                <span className="text-destructive">Couldn&apos;t load models. Type one.</span>
              ) : models ? (
                `${models.length} models`
              ) : undefined
            }
          >
            {models && modelChoice && modelChoice !== MANUAL && (
              <Button
                type="button"
                variant="ghost"
                size="icon-sm"
                aria-label={choicePinned ? "Unpin this model" : "Pin this model"}
                title={choicePinned ? "Unpin" : "Pin to the top"}
                onClick={() => pinToggle(modelChoice)}
              >
                {choicePinned ? <PinOff aria-hidden /> : <Pin aria-hidden />}
              </Button>
            )}
            <Button
              type="button"
              variant="ghost"
              size="icon-sm"
              aria-label="Load models"
              title={apiKey.trim() ? "Load models" : "Paste a key first"}
              disabled={load.isPending || !apiKey.trim()}
              onClick={() => load.mutate()}
            >
              <RefreshCw className={load.isPending ? "animate-spin" : undefined} aria-hidden />
            </Button>
            <Controller
              control={form.control}
              name="model_choice"
              render={({ field }) => (
                <Select value={field.value} onValueChange={field.onChange}>
                  <SelectTrigger id="model" className={`${FIELD} font-mono`}>
                    <SelectValue placeholder={models ? "Choose a model" : "Load models"} />
                  </SelectTrigger>
                  <SelectContent>
                    {pinned.length > 0 && (
                      <>
                        <SelectGroup>
                          <SelectLabel>Pinned</SelectLabel>
                          {pinned.map((model) => (
                            <SelectItem
                              key={model.id}
                              value={model.id}
                              className="font-mono"
                              trailing={
                                <PinButton
                                  pinned
                                  modelId={model.id}
                                  onToggle={() => pinToggle(model.id)}
                                />
                              }
                            >
                              {model.id}
                            </SelectItem>
                          ))}
                        </SelectGroup>
                        <SelectSeparator />
                      </>
                    )}
                    {others.map((model) => (
                      <SelectItem
                        key={model.id}
                        value={model.id}
                        className="font-mono"
                        trailing={
                          <PinButton
                            pinned={false}
                            modelId={model.id}
                            onToggle={() => pinToggle(model.id)}
                          />
                        }
                      >
                        {model.id}
                      </SelectItem>
                    ))}
                    <SelectItem value={MANUAL}>Type a model id</SelectItem>
                  </SelectContent>
                </Select>
              )}
            />
          </SettingRow>
          {manual && (
            <SettingRow label="Model id">
              <Input
                aria-label="Model id"
                className={`${FIELD} font-mono`}
                placeholder="model-id"
                {...form.register("manual_model")}
              />
            </SettingRow>
          )}
          <FieldError message={errors.manual_model?.message} />
        </SettingGroup>

        <div className="flex flex-wrap items-center justify-end gap-2">
          <span className="mr-auto text-sm" role="status">
            {test.isSuccess && (
              <span className="flex items-center gap-1.5">
                <CheckCircle2 className="size-4 text-emerald-500" aria-hidden />
                Works ({test.data.latency_ms} ms)
              </span>
            )}
            {test.isError && <span className="text-destructive">{errorMessage(test.error)}</span>}
          </span>
          <Button
            type="button"
            variant="ghost"
            disabled={test.isPending}
            onClick={form.handleSubmit((values) => test.mutate(values))}
          >
            {test.isPending && <Loader2 className="animate-spin" aria-hidden />}
            Test
          </Button>
          <Button
            type="submit"
            variant="outline"
            disabled={adding}
            title="Kept in memory until Kliprix stops"
          >
            {adding && add.variables?.kind === "session" && (
              <Loader2 className="animate-spin" aria-hidden />
            )}
            Save for this session
          </Button>
          <Button
            type="button"
            disabled={adding}
            title="Stored encrypted on this PC"
            onClick={form.handleSubmit((values) => add.mutate({ values, kind: "saved" }))}
          >
            {adding && add.variables?.kind === "saved" && (
              <Loader2 className="animate-spin" aria-hidden />
            )}
            Save
          </Button>
        </div>
      </form>

      <DeleteKeyDialog
        target={deleting}
        open={confirmOpen}
        pending={remove.isPending}
        onConfirm={(key) => remove.mutate(key)}
        onClose={() => setConfirmOpen(false)}
      />
    </div>
  );
}
