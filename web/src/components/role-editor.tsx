import { useEffect, useId, useRef, useState } from "react";
import { Pencil } from "lucide-react";
import { Badge } from "@/components/ui/badge";
import { Button } from "@/components/ui/button";
import { Input } from "@/components/ui/input";
import { EDIT_BOX, EditDelete, FormFooter, LABEL, RegistryList, Row, SELECT } from "@/components/registry-ui";
import {
  deleteRoleTemplate,
  editTaskRole,
  fetchAllowedProfiles,
  fetchRoleTemplates,
  putRoleTemplate,
  type AllowedProfile,
  type PlannerRole,
  type RoleItem,
  type RoleTemplate,
  type RoleTemplates,
} from "@/lib/api";
import { useLocale, type Locale } from "@/lib/i18n";
import { AGENT_PROFILE } from "@/lib/settings-pages";
import { useRegistry } from "@/lib/use-registry";

/** Editing roles: a task's role on the task page (a new version by the user), and a project's role templates. */

type Kind = PlannerRole["kind"];

const errorText = (err: unknown) => (err instanceof Error ? err.message : String(err));
const TEXTAREA =
  "w-full rounded-md border border-input bg-transparent px-3 py-2 font-mono text-xs text-foreground shadow-sm focus-visible:outline-none focus-visible:ring-1 focus-visible:ring-ring";
const builtinName = (kind: Kind, locale: Locale) =>
  locale === "zh"
    ? (kind === "work" ? "执行者" : "评审者")
    : (kind === "work" ? "Worker" : "Reviewer");

/** The profiles the project's Planners may choose that can run a role of `kind`; null while they load. */
function useAllowedProfiles(projectId: string | null, kind: Kind) {
  const [profiles, setProfiles] = useState<AllowedProfile[] | null>(projectId ? null : []);
  useEffect(() => {
    if (!projectId) return;
    let alive = true;
    fetchAllowedProfiles(projectId)
      .then((list) => alive && setProfiles(list.choosable))
      .catch(() => alive && setProfiles([]));
    return () => {
      alive = false;
    };
  }, [projectId]);
  const agent = kind === "work" ? "worker" : "reviewer";
  return profiles?.filter((p) => p.roles.includes(agent)) ?? null;
}

interface Definition {
  role_prompt: string;
  harness: string;
  profile_id: string;
  items: string[];
}

/** An item by its name, or its id when the catalog no longer has it. */
const itemName = (item: RoleItem) => (item.name ? `${item.name} (${item.kind})` : item.id);

/** The items a role may name (installed for roles here), and the ones it names that are not any more. */
function ItemChecks({
  available,
  named,
  value,
  onChange,
}: {
  available: RoleItem[] | null;
  named: RoleItem[];
  value: string[];
  onChange: (items: string[]) => void;
}) {
  const id = useId();
  const { tx } = useLocale();
  const gone = named.filter((item) => !available?.some((a) => a.id === item.id));
  const shown = [...(available ?? []), ...gone];
  const toggle = (itemId: string, on: boolean) =>
    onChange(on ? [...value, itemId] : value.filter((v) => v !== itemId));
  return (
    <fieldset className="space-y-1" aria-describedby={`${id}-help`}>
      <legend className={LABEL}>{tx("挂载能力项", "Items")}</legend>
      {shown.length > 0 && (
        <div className="flex flex-wrap gap-x-4 gap-y-1">
          {shown.map((item) => (
            <label key={item.id} className="inline-flex min-h-8 cursor-pointer items-center gap-1.5 text-xs">
              <input
                type="checkbox"
                className="h-4 w-4 accent-primary"
                checked={value.includes(item.id)}
                onChange={(e) => toggle(item.id, e.target.checked)}
              />
              {itemName(item)}
              {gone.includes(item) && (
                <Badge variant="warning">{tx("当前未安装给角色使用", "not installed for roles now")}</Badge>
              )}
            </label>
          ))}
        </div>
      )}
      <p id={`${id}-help`} className="text-xs text-muted-foreground">
        {available === null
          ? tx("正在加载已安装给角色的能力项…", "Loading the items installed for roles…")
          : available.length === 0
            ? tx(
                "当前项目没有可供角色指定的能力项：请先在 Skills 标签页中以「供指定角色使用」方式安装 Skill 或 MCP 服务。",
                "No skill or MCP server is installed for roles here: install one for \"roles naming it\" in the Skills tab.",
              )
            : tx(
                "除内置角色默认加载项外，此角色运行时额外加载的 Skill 和 MCP 服务。",
                "Skills and MCP servers its runs load besides the built-in role's.",
              )}
      </p>
    </fieldset>
  );
}

/** A role's prompt, harness and profile; a profile the project allows its Planners, that can run its kind. */
function DefinitionFields({
  projectId,
  kind,
  draft,
  onChange,
  limit,
  autoFocus = false,
  available,
  named,
}: {
  projectId: string | null;
  kind: Kind;
  draft: Definition;
  onChange: (draft: Definition) => void;
  limit?: number;
  /** Focus the role prompt when the form opens. */
  autoFocus?: boolean;
  /** The items a role may name here; null while they load. */
  available: RoleItem[] | null;
  /** The items the role or template names now. */
  named: RoleItem[];
}) {
  const id = useId();
  const { locale, tx } = useLocale();
  const profiles = useAllowedProfiles(projectId, kind);
  const { registry } = useRegistry();
  const set = (field: keyof Definition) => (e: { target: { value: string } }) =>
    onChange({ ...draft, [field]: e.target.value });
  // A profile the list no longer holds stays chosen until the user picks another, so saving says why.
  const listed = profiles?.some((p) => p.profile_id === draft.profile_id);
  const builtin = builtinName(kind, locale);
  return (
    <>
      <div className="space-y-1">
        <label htmlFor={`${id}-prompt`} className={LABEL}>
          {tx("角色提示词", "Role prompt")}
        </label>
        <textarea
          id={`${id}-prompt`}
          value={draft.role_prompt}
          onChange={set("role_prompt")}
          rows={8}
          maxLength={limit}
          required
          autoFocus={autoFocus}
          className={TEXTAREA}
        />
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-harness`} className={LABEL}>
          {tx("行为约束（Harness）", "Harness")}
        </label>
        <textarea
          id={`${id}-harness`}
          value={draft.harness}
          onChange={set("harness")}
          rows={3}
          maxLength={limit}
          aria-describedby={`${id}-harness-help`}
          className={TEXTAREA}
        />
        <p id={`${id}-harness-help`} className="text-xs text-muted-foreground">
          {tx(
            "留空则继承当前生效的工作风格约束；系统安全边界始终附加在其后。",
            "Empty: the working style that applies. The boundaries always follow it.",
          )}
        </p>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-profile`} className={LABEL}>
          {tx(AGENT_PROFILE.nameZh, AGENT_PROFILE.name)}
        </label>
        <select
          id={`${id}-profile`}
          value={draft.profile_id}
          onChange={set("profile_id")}
          disabled={profiles === null}
          aria-describedby={`${id}-profile-help`}
          className={SELECT}
        >
          <option value="">{tx(`跟随内置${builtin}`, `As the built-in ${builtin}`)}</option>
          {draft.profile_id && profiles && !listed && (
            <option value={draft.profile_id}>{tx("不在当前项目允许列表中", "Not on the project's list")}</option>
          )}
          {profiles?.map((p) => {
            const profile = registry?.profiles.find((profile) => profile.profile_id === p.profile_id);
            return (
              <option key={p.profile_id} value={p.profile_id}>
                {p.name}{profile?.provider.enabled === false ? tx(" · 供应商已停用", " · provider disabled") : ""}
              </option>
            );
          })}
        </select>
        <p id={`${id}-profile-help`} className="text-xs text-muted-foreground">
          {profiles?.length === 0
            ? tx(
                `当前没有可运行此角色的 ${AGENT_PROFILE.nameZh}：将跟随内置${builtin}运行。`,
                `No ${AGENT_PROFILE.name} can run this role: it runs as the built-in ${builtin}.`,
              )
            : tx(
                `可选择项目允许规划者使用的任意 ${AGENT_PROFILE.nameZh}（见「${AGENT_PROFILE.pluralZh}」标签页）。`,
                `Any ${AGENT_PROFILE.name} the project allows its Planners (${AGENT_PROFILE.plural} tab).`,
              )}
        </p>
      </div>
      <ItemChecks
        available={available}
        named={named}
        value={draft.items}
        onChange={(items) => onChange({ ...draft, items })}
      />
    </>
  );
}

/** The items a role of project ``projectId`` may name; null while they load. */
function useRoleItems(projectId: string | null) {
  const [items, setItems] = useState<RoleItem[] | null>(projectId ? null : []);
  useEffect(() => {
    if (!projectId) return;
    let alive = true;
    fetchRoleTemplates(projectId)
      .then((data) => alive && setItems(data.role_items))
      .catch(() => alive && setItems([]));
    return () => {
      alive = false;
    };
  }, [projectId]);
  return items;
}

/** The user's edit of a task's role: its whole definition as a new version; the kind stays. */
export function TaskRoleEditor({
  taskId,
  projectId,
  role,
  onSaved,
}: {
  taskId: string;
  projectId: string | null;
  role: PlannerRole;
  onSaved: () => void;
}) {
  const { tx } = useLocale();
  const [open, setOpen] = useState(false);
  const [draft, setDraft] = useState<Definition>({ role_prompt: "", harness: "", profile_id: "", items: [] });
  const available = useRoleItems(open ? projectId : null);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  // Closing the form gives the focus back to Edit.
  const editRef = useRef<HTMLButtonElement>(null);
  const wasOpen = useRef(false);
  useEffect(() => {
    if (!open && wasOpen.current) editRef.current?.focus();
    wasOpen.current = open;
  }, [open]);
  const start = () => {
    setDraft({ role_prompt: role.role_prompt, harness: role.harness ?? "", profile_id: role.profile?.profile_id ?? "",
               items: role.items.map((item) => item.id) });
    setError("");
    setOpen(true);
  };
  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      await editTaskRole(taskId, role.id, {
        role_prompt: draft.role_prompt,
        harness: draft.harness.trim() ? draft.harness : null,
        profile_id: draft.profile_id || null,
        items: draft.items,
      });
      setOpen(false);
      onSaved();
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };
  if (!open) {
    return (
      <Button
        ref={editRef}
        type="button"
        variant="outline"
        size="sm"
        onClick={start}
        aria-label={tx(`编辑角色 ${role.id}`, `Edit role ${role.id}`)}
      >
        <Pencil className="h-3.5 w-3.5" /> {tx("编辑", "Edit")}
      </Button>
    );
  }
  return (
    <form onSubmit={save} className={`${EDIT_BOX} space-y-3`} aria-label={tx(`编辑角色 ${role.id}`, `Edit role ${role.id}`)}>
      <DefinitionFields
        projectId={projectId}
        kind={role.kind}
        draft={draft}
        onChange={setDraft}
        autoFocus
        available={available}
        named={role.items}
      />
      <p className="text-xs text-muted-foreground">
        {tx(
          `保存后将由你写入 v${role.version + 1}。此后启动的步骤将使用该版本；任务规划者会收到通知，且之后不可再修改此角色。`,
          `Saving writes v${role.version + 1} by you. The steps that start from then on run it; the task's Planner is told, and cannot change this role afterwards.`,
        )}
      </p>
      <FormFooter
        error={error}
        busy={busy}
        submit={tx(`保存 v${role.version + 1}`, `Save v${role.version + 1}`)}
        onCancel={() => setOpen(false)}
      />
    </form>
  );
}

// --- A project's role templates ---

const EMPTY_TEMPLATE = {
  key: "", kind: "work" as Kind, description: "", role_prompt: "", harness: "", profile_id: "", items: [] as string[],
};
type TemplateDraft = typeof EMPTY_TEMPLATE;

function TemplateForm({
  projectId,
  template,
  limit,
  available,
  onSaved,
  onCancel,
}: {
  projectId: string;
  /** null: a new one. */
  template: RoleTemplate | null;
  limit: number;
  available: RoleItem[];
  onSaved: (templates: RoleTemplates) => void;
  onCancel: () => void;
}) {
  const id = useId();
  const { tx } = useLocale();
  const [draft, setDraft] = useState<TemplateDraft>(
    template
      ? { key: template.key, kind: template.kind, description: template.description, role_prompt: template.role_prompt,
          harness: template.harness ?? "", profile_id: template.profile?.profile_id ?? "",
          items: template.items.map((item) => item.id) }
      : EMPTY_TEMPLATE,
  );
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const save = async (e: React.FormEvent) => {
    e.preventDefault();
    setBusy(true);
    try {
      onSaved(
        await putRoleTemplate(projectId, draft.key.trim(), {
          kind: draft.kind,
          description: draft.description,
          role_prompt: draft.role_prompt,
          harness: draft.harness.trim() ? draft.harness : null,
          profile_id: draft.profile_id || null,
          items: draft.items,
        }),
      );
    } catch (err) {
      setError(errorText(err));
    } finally {
      setBusy(false);
    }
  };
  return (
    <form
      onSubmit={save}
      className="space-y-3"
      aria-label={
        template
          ? tx(`编辑角色模板 ${template.key}`, `Edit role template ${template.key}`)
          : tx("新建角色模板", "New role template")
      }
    >
      <div className="grid gap-3 sm:grid-cols-2">
        <div className="space-y-1">
          <label htmlFor={`${id}-key`} className={LABEL}>
            {tx("标识键（Key）", "Key")}
          </label>
          <Input
            id={`${id}-key`}
            value={draft.key}
            onChange={(e) => setDraft({ ...draft, key: e.target.value })}
            disabled={!!template}
            autoFocus={!template}
            required
            maxLength={32}
            placeholder={tx("例如 security-review", "e.g. security-review")}
            aria-describedby={`${id}-key-help`}
            className="font-mono"
          />
          <p id={`${id}-key-help`} className="text-xs text-muted-foreground">
            {tx(
              "仅支持字母、数字、'-'、'_' 或 '.'；复制为任务角色后作为其 ID。",
              "Letters, digits, '-', '_' or '.'; the id a copied role gets.",
            )}
          </p>
        </div>
        <div className="space-y-1">
          <label htmlFor={`${id}-kind`} className={LABEL}>
            {tx("角色类型", "Kind")}
          </label>
          <select
            id={`${id}-kind`}
            value={draft.kind}
            onChange={(e) => setDraft({ ...draft, kind: e.target.value as Kind, profile_id: "" })}
            className={SELECT}
          >
            <option value="work">
              {tx("执行（Work）：代替内置执行者运行步骤", "Work: runs a step in the built-in Worker's place")}
            </option>
            <option value="review">
              {tx("评审（Review）：在内置评审者之后验收步骤", "Review: reviews a step after the built-in Reviewer")}
            </option>
          </select>
        </div>
      </div>
      <div className="space-y-1">
        <label htmlFor={`${id}-description`} className={LABEL}>
          {tx("适用场景", "When it fits")}
        </label>
        <Input
          id={`${id}-description`}
          value={draft.description}
          onChange={(e) => setDraft({ ...draft, description: e.target.value })}
          maxLength={300}
          placeholder={tx("例如：涉及认证或权限改动的步骤", "e.g. steps that change authentication or permissions")}
          aria-describedby={`${id}-description-help`}
        />
        <p id={`${id}-description-help`} className="text-xs text-muted-foreground">
          {tx(
            "规划者会结合模板标识键阅读此说明，以判断某一步是否需要套用该模板。",
            "The Planner reads this line with the template's key to decide whether a step needs it.",
          )}
        </p>
      </div>
      <DefinitionFields
        projectId={projectId}
        kind={draft.kind}
        draft={draft}
        onChange={(d) => setDraft({ ...draft, ...d })}
        limit={limit}
        autoFocus={!!template}
        available={available}
        named={template?.items ?? []}
      />
      <FormFooter
        error={error}
        busy={busy}
        submit={template ? tx("保存", "Save") : tx("添加模板", "Add template")}
        onCancel={onCancel}
      />
    </form>
  );
}

function TemplateRow({
  projectId,
  template,
  limit,
  available,
  onTemplates,
}: {
  projectId: string;
  template: RoleTemplate;
  limit: number;
  available: RoleItem[];
  onTemplates: (templates: RoleTemplates) => void;
}) {
  const { locale, tx } = useLocale();
  const [editing, setEditing] = useState(false);
  const [error, setError] = useState("");
  const [busy, setBusy] = useState(false);
  const remove = async () => {
    if (
      !confirm(
        tx(
          `确定删除角色模板「${template.key}」？已复制为任务角色的版本会保留。`,
          `Delete role template "${template.key}"? Task roles copied from it keep their versions.`,
        ),
      )
    ) {
      return;
    }
    setBusy(true);
    try {
      onTemplates(await deleteRoleTemplate(projectId, template.key));
    } catch (err) {
      setError(errorText(err));
      setBusy(false);
    }
  };
  const builtin = builtinName(template.kind, locale);
  return (
    <Row
      title={
        <>
          <span className="break-all font-mono text-sm font-semibold">{template.key}</span>
          <Badge variant="outline">
            {template.kind === "work" ? tx("执行", "Work") : tx("评审", "Review")}
          </Badge>
          <span className="text-xs">
            <span className="text-muted-foreground">{tx("配置方案", "Profile")}</span>{" "}
            {template.profile ? template.profile.name : tx(`跟随内置${builtin}`, `as the built-in ${builtin}`)}
          </span>
          {template.profile && !template.profile.allowed && (
            <Badge
              variant="warning"
              title={tx(
                "当前项目已不再允许此配置方案：复制为任务角色时将忽略该项",
                "The project no longer allows this profile: a copy leaves it out",
              )}
            >
              {tx("当前不允许", "not allowed now")}
            </Badge>
          )}
        </>
      }
      actions={
        <EditDelete
          what={tx("角色模板", "role template")}
          name={template.key}
          editing={editing}
          busy={busy}
          onEdit={() => setEditing(!editing)}
          onDelete={remove}
        />
      }
      below={
        <>
          {error && <p role="alert" className="text-xs text-destructive">{error}</p>}
          {editing && (
            <div className={EDIT_BOX}>
              <TemplateForm
                projectId={projectId}
                template={template}
                limit={limit}
                available={available}
                onSaved={(templates) => {
                  setEditing(false);
                  onTemplates(templates);
                }}
                onCancel={() => setEditing(false)}
              />
            </div>
          )}
        </>
      }
    >
      <p className="text-xs">
        {template.description || <span className="text-muted-foreground">{tx("暂无说明", "No description")}</span>}
      </p>
      {template.items.length > 0 && (
        <p className="text-xs">
          <span className="text-muted-foreground">{tx("能力项", "Items")}</span> {template.items.map(itemName).join(", ")}
        </p>
      )}
      <p className="line-clamp-2 whitespace-pre-wrap break-words font-mono text-xs text-muted-foreground">
        {template.role_prompt}
      </p>
    </Row>
  );
}

/** The project's role templates, which its tasks' Planners copy as task roles; whether they can depends on the
 * project's Planner roles setting. */
export function ProjectRoleTemplates({ projectId, rolesOn }: { projectId: string; rolesOn: boolean }) {
  const { tx } = useLocale();
  const [data, setData] = useState<RoleTemplates | null>(null);
  const [error, setError] = useState("");
  useEffect(() => {
    let alive = true;
    fetchRoleTemplates(projectId)
      .then((d) => alive && setData(d))
      .catch((err) => alive && setError(errorText(err)));
    return () => {
      alive = false;
    };
  }, [projectId]);
  if (error) return <p role="alert" className="text-sm text-destructive">{error}</p>;
  if (!data) return <p className="text-sm text-muted-foreground">{tx("正在加载…", "Loading…")}</p>;
  return (
    <div className="space-y-3">
      {!rolesOn && (
        <p role="status" className="rounded-md border border-warning/40 px-3 py-2 text-xs">
          {tx(
            "当前项目已关闭「规划者自定义角色」，因此规划者不会定义任务角色或套用模板。可在项目「设置」标签页中开启。",
            "Planner roles are off for this project, so its Planners define no roles and use no template. Turn them on in the Settings tab.",
          )}
        </p>
      )}
      <RegistryList
        title={tx("角色模板", "Role templates")}
        hint={tx("当任务步骤匹配时，任务规划者会自动复制对应模板。", "A task's Planner copies one when a step fits it.")}
        addLabel={tx("新建模板", "New template")}
        form={(close) => (
          <TemplateForm
            projectId={projectId}
            template={null}
            limit={data.role_text_max_chars}
            available={data.role_items}
            onSaved={(templates) => {
              close();
              setData(templates);
            }}
            onCancel={close}
          />
        )}
      >
        {data.templates.length === 0 && (
          <li className="px-5 py-3 text-xs text-muted-foreground">{tx("暂无角色模板。", "No templates yet.")}</li>
        )}
        {data.templates.map((template) => (
          <TemplateRow
            key={template.key}
            projectId={projectId}
            template={template}
            limit={data.role_text_max_chars}
            available={data.role_items}
            onTemplates={setData}
          />
        ))}
      </RegistryList>
    </div>
  );
}
