import {
  ButtonItem,
  Field,
  PanelSection,
  PanelSectionRow,
  SliderField,
  Spinner,
  TextField,
  ToggleField,
} from "@decky/ui";
import {
  addEventListener,
  callable,
  definePlugin,
  removeEventListener,
} from "@decky/api";
import { useEffect, useState } from "react";
import { FaRobot } from "react-icons/fa";

type Settings = {
  vibePath: string;
  workdir: string;
  maxTurns: number;
  maxPrice: number;
  timeoutSeconds: number;
  enabledTools: string;
  trustWorkdir: boolean;
};

type RoutineSettings = Omit<Settings, "vibePath">;
type PresetValues = Partial<RoutineSettings>;

type Routine = {
  id: string;
  name: string;
  prompt: string;
  continueSession: boolean;
  sessionId: string | null;
  settings: RoutineSettings;
  createdAt: string;
  updatedAt: string;
};

type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  error: boolean;
  timestamp: string;
  routineName?: string;
};

type AuthStatus = "unknown" | "configured" | "missing" | "starting" | "waiting" | "cancelling" | "error";

type PluginState = {
  settings: Settings;
  messages: ChatMessage[];
  routines: Routine[];
  sessionId: string | null;
  running: boolean;
  stopping: boolean;
  vibeAvailable: boolean;
  vibeVersion: string | null;
  vibeError: string | null;
  authStatus: AuthStatus;
  authError: string | null;
};

type ActionResult = {
  ok: boolean;
  error?: string;
  state: PluginState;
  signInUrl?: string;
};

type View = "chat" | "settings" | "routines" | "routineEdit" | "routineConfirm";

const getState = callable<[], PluginState>("get_state");
const checkVibe = callable<[], ActionResult>("check_vibe");
const saveSettings = callable<[Settings], ActionResult>("save_settings");
const startPrompt = callable<[string, boolean], ActionResult>("start_prompt");
const stopPrompt = callable<[], ActionResult>("stop_prompt");
const clearHistory = callable<[], ActionResult>("clear_history");
const startLogin = callable<[], ActionResult>("start_login");
const cancelLogin = callable<[], ActionResult>("cancel_login");
const saveRoutine = callable<[Routine], ActionResult>("save_routine");
const deleteRoutine = callable<[string], ActionResult>("delete_routine");
const startRoutine = callable<[string], ActionResult>("start_routine");

const PRESETS: { id: string; label: string; description: string; values: PresetValues }[] = [
  {
    id: "chat",
    label: "Discussion",
    description: "Aucun outil, aucune commande exécutée.",
    values: { enabledTools: "", trustWorkdir: false, maxTurns: 6, maxPrice: 0.5, timeoutSeconds: 300 },
  },
  {
    id: "read",
    label: "Lecture seule",
    description: "Autorise read_file et grep, sans commande shell.",
    values: { enabledTools: "read_file, grep", trustWorkdir: false, maxTurns: 8, maxPrice: 0.5, timeoutSeconds: 300 },
  },
  {
    id: "maintenance",
    label: "Maintenance",
    description: "Autorise bash* et la configuration du projet, avec auto-approbation.",
    values: { enabledTools: "read_file, grep, bash*", trustWorkdir: true, maxTurns: 12, maxPrice: 1, timeoutSeconds: 600 },
  },
];

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : String(error);
}

function routineSettings(settings: Settings): RoutineSettings {
  return {
    workdir: settings.workdir,
    maxTurns: settings.maxTurns,
    maxPrice: settings.maxPrice,
    timeoutSeconds: settings.timeoutSeconds,
    enabledTools: settings.enabledTools,
    trustWorkdir: settings.trustWorkdir,
  };
}

function emptyRoutine(settings: Settings): Routine {
  return {
    id: "",
    name: "",
    prompt: "",
    continueSession: false,
    sessionId: null,
    settings: routineSettings(settings),
    createdAt: "",
    updatedAt: "",
  };
}

function PresetButtons({
  onApply,
  disabled,
}: {
  onApply: (values: PresetValues) => void;
  disabled?: boolean;
}) {
  return (
    <PanelSection title="Réglages types">
      {PRESETS.map((preset) => (
        <PanelSectionRow key={preset.id}>
          <ButtonItem layout="below" onClick={() => onApply(preset.values)} disabled={disabled}>
            {preset.label}
          </ButtonItem>
          <div style={{ fontSize: 11, opacity: 0.75, marginTop: 4 }}>{preset.description}</div>
        </PanelSectionRow>
      ))}
    </PanelSection>
  );
}

function RoutineSettingsFields({
  settings,
  onChange,
  disabled,
}: {
  settings: RoutineSettings;
  onChange: (settings: RoutineSettings) => void;
  disabled?: boolean;
}) {
  const update = <K extends keyof RoutineSettings>(key: K, value: RoutineSettings[K]) => {
    onChange({ ...settings, [key]: value });
  };

  return (
    <>
      <TextField
        label="Dossier de travail"
        description="Projet dans lequel Vibe doit travailler"
        value={settings.workdir}
        disabled={disabled}
        onChange={(event) => update("workdir", event.target.value)}
      />
      <SliderField
        label="Tours maximum"
        value={settings.maxTurns}
        min={1}
        max={20}
        step={1}
        showValue
        editableValue
        valueSuffix=" tours"
        disabled={disabled}
        onChange={(value) => update("maxTurns", value)}
      />
      <SliderField
        label="Budget maximum par requête"
        value={settings.maxPrice}
        min={0.05}
        max={5}
        step={0.05}
        showValue
        editableValue
        valueSuffix=" $"
        disabled={disabled}
        onChange={(value) => update("maxPrice", value)}
      />
      <SliderField
        label="Délai maximum"
        value={settings.timeoutSeconds}
        min={30}
        max={900}
        step={30}
        showValue
        editableValue
        valueSuffix=" s"
        disabled={disabled}
        onChange={(value) => update("timeoutSeconds", value)}
      />
      <TextField
        label="Outils autorisés"
        description="Vide = aucun outil. Exemples: read_file, grep ou bash*. Séparez les motifs par des virgules."
        value={settings.enabledTools}
        disabled={disabled}
        onChange={(event) => update("enabledTools", event.target.value)}
      />
      <PanelSectionRow>
        <div style={{ color: "#ffb700", fontSize: 12, lineHeight: 1.4 }}>
          Attention: le mode programmatique de Vibe auto-approuve les outils activés. Laissez ce champ vide si vous voulez uniquement discuter.
        </div>
      </PanelSectionRow>
      <ToggleField
        label="Faire confiance au dossier"
        description="Charge la configuration du projet pour cette exécution. Activez uniquement pour du code de confiance."
        checked={settings.trustWorkdir}
        disabled={disabled}
        onChange={(value) => update("trustWorkdir", value)}
      />
    </>
  );
}

function SettingsView({
  settings,
  onBack,
  onSaved,
}: {
  settings: Settings;
  onBack: () => void;
  onSaved: (state: PluginState) => void;
}) {
  const [draft, setDraft] = useState<Settings>({ ...settings });
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const result = await saveSettings(draft);
      if (!result.ok) {
        setError(result.error ?? "Enregistrement impossible.");
        return;
      }
      onSaved(result.state);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <PanelSection title="Paramètres Vibe">
        <TextField
          label="Chemin de Vibe CLI"
          description="Commande dans le PATH ou chemin absolu, par exemple /home/deck/.local/bin/vibe"
          value={draft.vibePath}
          disabled={saving}
          onChange={(event) => setDraft((current) => ({ ...current, vibePath: event.target.value }))}
        />
        <RoutineSettingsFields
          settings={draft}
          disabled={saving}
          onChange={(next) => setDraft((current) => ({ ...current, ...next }))}
        />
      </PanelSection>
      <PresetButtons
        disabled={saving}
        onApply={(values) => setDraft((current) => ({ ...current, ...values }))}
      />
      <PanelSection title="Validation">
        {error && <PanelSectionRow><div style={{ color: "#ff6b6b" }}>{error}</div></PanelSectionRow>}
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={save} disabled={saving}>
            {saving ? "Enregistrement…" : "Enregistrer"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={onBack} disabled={saving}>Retour</ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

function AuthPanel({
  state,
  onState,
}: {
  state: PluginState;
  onState: (state: PluginState) => void;
}) {
  const [error, setError] = useState<string | null>(null);
  const busy = state.authStatus === "starting" || state.authStatus === "waiting" || state.authStatus === "cancelling";

  const login = async () => {
    setError(null);
    try {
      const result = await startLogin();
      onState(result.state);
      if (!result.ok) {
        setError(result.error ?? "Connexion impossible.");
        return;
      }
      if (!result.signInUrl) {
        setError("L’URL de connexion Mistral est absente.");
        const cancellation = await cancelLogin();
        onState(cancellation.state);
        return;
      }
      try {
        SteamClient.System.OpenInSystemBrowser(result.signInUrl);
      } catch (caught) {
        setError(errorMessage(caught));
        await cancelLogin();
      }
    } catch (caught) {
      setError(errorMessage(caught));
    }
  };

  const cancel = async () => {
    try {
      const result = await cancelLogin();
      onState(result.state);
      if (!result.ok) {
        setError(result.error ?? "Annulation impossible.");
      }
    } catch (caught) {
      setError(errorMessage(caught));
    }
  };

  if (state.authStatus === "configured") {
    return (
      <PanelSectionRow>
        <div style={{ color: "#8bc34a", fontSize: 12 }}>Clé Mistral configurée.</div>
      </PanelSectionRow>
    );
  }

  return (
    <PanelSection title="Connexion Mistral">
      <PanelSectionRow>
        <div style={{ fontSize: 12, lineHeight: 1.4 }}>
          {state.authStatus === "starting" && "Initialisation de la connexion…"}
          {state.authStatus === "waiting" && "Terminez la connexion dans le navigateur Steam, puis revenez ici."}
          {state.authStatus === "cancelling" && "Annulation de la connexion…"}
          {(state.authStatus === "missing" || state.authStatus === "unknown") && "Aucune clé Mistral n’est configurée pour Vibe."}
          {state.authStatus === "error" && (state.authError ?? "La connexion Mistral a échoué.")}
        </div>
      </PanelSectionRow>
      {error && <PanelSectionRow><div style={{ color: "#ff6b6b", fontSize: 12 }}>{error}</div></PanelSectionRow>}
      {state.authStatus === "waiting" ? (
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={cancel}>Annuler la connexion</ButtonItem>
        </PanelSectionRow>
      ) : (
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={login} disabled={busy}>
            {state.authStatus === "error" ? "Réessayer la connexion" : "Se connecter avec Mistral"}
          </ButtonItem>
        </PanelSectionRow>
      )}
    </PanelSection>
  );
}

function RoutineEditView({
  routine,
  defaults,
  onBack,
  onSaved,
}: {
  routine: Routine | null;
  defaults: Settings;
  onBack: () => void;
  onSaved: (state: PluginState) => void;
}) {
  const [draft, setDraft] = useState<Routine>(() => routine ? copyRoutine(routine) : emptyRoutine(defaults));
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const save = async () => {
    setSaving(true);
    setError(null);
    try {
      const result = await saveRoutine(draft);
      if (!result.ok) {
        setError(result.error ?? "Enregistrement impossible.");
        return;
      }
      onSaved(result.state);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setSaving(false);
    }
  };

  return (
    <>
      <PanelSection title={routine ? "Modifier la routine" : "Nouvelle routine"}>
        <TextField
          label="Nom"
          placeholder="Ex. Mettre à jour mes plugins"
          value={draft.name}
          disabled={saving}
          onChange={(event) => setDraft((current) => ({ ...current, name: event.target.value }))}
        />
        <Field
          label="Prompt"
          description="Instructions réutilisables. Vous pourrez les vérifier avant chaque exécution."
          childrenLayout="below"
        >
          <textarea
            aria-label="Prompt de la routine"
            rows={6}
            value={draft.prompt}
            disabled={saving}
            onChange={(event) => setDraft((current) => ({ ...current, prompt: event.target.value }))}
            style={{
              width: "100%",
              minHeight: 120,
              padding: 8,
              boxSizing: "border-box",
              resize: "vertical",
              color: "inherit",
              background: "rgba(0, 0, 0, 0.25)",
              border: "1px solid rgba(255, 255, 255, 0.2)",
              borderRadius: 4,
              fontFamily: "inherit",
            }}
          />
        </Field>
        <ToggleField
          label="Reprendre la session de la routine"
          description="Conserve un contexte séparé de la conversation principale."
          checked={draft.continueSession}
          disabled={saving}
          onChange={(value) => setDraft((current) => ({ ...current, continueSession: value }))}
        />
        <RoutineSettingsFields
          settings={draft.settings}
          disabled={saving}
          onChange={(settings) => setDraft((current) => ({ ...current, settings }))}
        />
      </PanelSection>
      <PresetButtons
        disabled={saving}
        onApply={(values) => setDraft((current) => ({
          ...current,
          settings: { ...current.settings, ...values },
        }))}
      />
      <PanelSection title="Validation">
        {error && <PanelSectionRow><div style={{ color: "#ff6b6b" }}>{error}</div></PanelSectionRow>}
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={save} disabled={saving}>
            {saving ? "Enregistrement…" : "Enregistrer la routine"}
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={onBack} disabled={saving}>Retour</ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

function copyRoutine(routine: Routine): Routine {
  return { ...routine, settings: { ...routine.settings } };
}

function RoutinesView({
  routines,
  running,
  onBack,
  onNew,
  onEdit,
  onRun,
  onState,
}: {
  routines: Routine[];
  running: boolean;
  onBack: () => void;
  onNew: () => void;
  onEdit: (routine: Routine) => void;
  onRun: (routine: Routine) => void;
  onState: (state: PluginState) => void;
}) {
  const [deleteCandidate, setDeleteCandidate] = useState<Routine | null>(null);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);

  const confirmDelete = async () => {
    if (!deleteCandidate) {
      return;
    }
    setBusy(true);
    setError(null);
    try {
      const result = await deleteRoutine(deleteCandidate.id);
      onState(result.state);
      if (!result.ok) {
        setError(result.error ?? "Suppression impossible.");
        return;
      }
      setDeleteCandidate(null);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <>
      <PanelSection title="Routines">
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={onNew} disabled={running || busy}>Nouvelle routine</ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={onBack} disabled={busy}>Retour</ButtonItem>
        </PanelSectionRow>
        {error && <PanelSectionRow><div style={{ color: "#ff6b6b" }}>{error}</div></PanelSectionRow>}
        {routines.length === 0 && (
          <PanelSectionRow><div style={{ fontSize: 12, opacity: 0.75 }}>Créez un prompt réutilisable pour vos maintenances.</div></PanelSectionRow>
        )}
      </PanelSection>
      {deleteCandidate && (
        <PanelSection title={`Supprimer « ${deleteCandidate.name} » ?`}>
          <PanelSectionRow><div style={{ fontSize: 12 }}>Les journaux Vibe ne seront pas supprimés.</div></PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={confirmDelete} disabled={busy}>Confirmer la suppression</ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => setDeleteCandidate(null)} disabled={busy}>Annuler</ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      )}
      {routines.map((routine) => (
        <PanelSection key={routine.id} title={routine.name}>
          <PanelSectionRow>
            <div style={{ fontSize: 12, maxHeight: 140, overflowY: "auto", whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>
              {routine.prompt}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <div style={{ fontSize: 11, opacity: 0.75, overflowWrap: "anywhere" }}>
              {routine.settings.workdir}
              <br />
              Outils: {routine.settings.enabledTools.trim() || "aucun"}
            </div>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => onRun(routine)} disabled={running || busy}>Exécuter</ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => onEdit(routine)} disabled={running || busy}>Modifier</ButtonItem>
          </PanelSectionRow>
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={() => setDeleteCandidate(routine)} disabled={running || busy}>Supprimer</ButtonItem>
          </PanelSectionRow>
        </PanelSection>
      ))}
    </>
  );
}

function RoutineConfirmView({
  routine,
  onBack,
  onDone,
}: {
  routine: Routine;
  onBack: () => void;
  onDone: (state: PluginState) => void;
}) {
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState<string | null>(null);
  const hasTools = Boolean(routine.settings.enabledTools.trim() || routine.settings.trustWorkdir);

  const run = async () => {
    setBusy(true);
    setError(null);
    try {
      const result = await startRoutine(routine.id);
      if (!result.ok) {
        setError(result.error ?? "Exécution impossible.");
        return;
      }
      onDone(result.state);
    } catch (caught) {
      setError(errorMessage(caught));
    } finally {
      setBusy(false);
    }
  };

  return (
    <PanelSection title={`Exécuter « ${routine.name} » ?`}>
      <PanelSectionRow>
        <div style={{ fontSize: 12, whiteSpace: "pre-wrap", overflowWrap: "anywhere" }}>{routine.prompt}</div>
      </PanelSectionRow>
      <PanelSectionRow>
        <div style={{ fontSize: 12, lineHeight: 1.5, overflowWrap: "anywhere" }}>
          Dossier: {routine.settings.workdir}
          <br />
          Outils: {routine.settings.enabledTools.trim() || "aucun"}
          <br />
          Confiance au dossier: {routine.settings.trustWorkdir ? "oui" : "non"}
          <br />
          Budget: {routine.settings.maxPrice} $ · Tours: {routine.settings.maxTurns} · Délai: {routine.settings.timeoutSeconds} s
        </div>
      </PanelSectionRow>
      {hasTools && (
        <PanelSectionRow>
          <div style={{ color: "#ffb700", fontSize: 12, lineHeight: 1.4 }}>
            Cette routine peut exécuter des commandes et modifier des fichiers. Les outils activés sont auto-approuvés par Vibe. Vérifiez le prompt et le dossier avant de continuer.
          </div>
        </PanelSectionRow>
      )}
      {error && <PanelSectionRow><div style={{ color: "#ff6b6b" }}>{error}</div></PanelSectionRow>}
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={run} disabled={busy}>
          {busy ? "Démarrage…" : "Confirmer et exécuter"}
        </ButtonItem>
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={onBack} disabled={busy}>Annuler</ButtonItem>
      </PanelSectionRow>
    </PanelSection>
  );
}

function Content() {
  const [state, setState] = useState<PluginState | null>(null);
  const [prompt, setPrompt] = useState("");
  const [continueSession, setContinueSession] = useState(true);
  const [view, setView] = useState<View>("chat");
  const [editingRoutine, setEditingRoutine] = useState<Routine | null>(null);
  const [pendingRoutine, setPendingRoutine] = useState<Routine | null>(null);
  const [actionError, setActionError] = useState<string | null>(null);

  useEffect(() => {
    let active = true;
    const listener = addEventListener<[PluginState]>("vibe_state", (nextState) => {
      if (active) {
        setState(nextState);
      }
    });
    getState()
      .then((nextState) => {
        if (active) {
          setState(nextState);
        }
      })
      .catch((caught) => {
        if (active) {
          setActionError(errorMessage(caught));
        }
      });
    return () => {
      active = false;
      removeEventListener("vibe_state", listener);
    };
  }, []);

  const applyResult = (result: ActionResult) => {
    setState(result.state);
    if (!result.ok) {
      setActionError(result.error ?? "Action impossible.");
      return false;
    }
    setActionError(null);
    return true;
  };

  const send = async () => {
    const message = prompt.trim();
    if (!message || !state || state.running) {
      return;
    }
    setActionError(null);
    try {
      const result = await startPrompt(message, continueSession);
      if (applyResult(result)) {
        setPrompt("");
      }
    } catch (caught) {
      setActionError(errorMessage(caught));
    }
  };

  const stop = async () => {
    try {
      applyResult(await stopPrompt());
    } catch (caught) {
      setActionError(errorMessage(caught));
    }
  };

  const newSession = async () => {
    try {
      if (applyResult(await clearHistory())) {
        setContinueSession(true);
      }
    } catch (caught) {
      setActionError(errorMessage(caught));
    }
  };

  const refreshVibe = async () => {
    try {
      applyResult(await checkVibe());
    } catch (caught) {
      setActionError(errorMessage(caught));
    }
  };

  if (!state) {
    return (
      <PanelSection title="Vibe CLI">
        <PanelSectionRow>
          <Spinner style={{ width: 24, height: 24 }} />
          <span style={{ marginLeft: 8 }}>Chargement…</span>
        </PanelSectionRow>
      </PanelSection>
    );
  }

  if (view === "routineEdit") {
    return (
      <RoutineEditView
        routine={editingRoutine}
        defaults={state.settings}
        onBack={() => setView("routines")}
        onSaved={(nextState) => {
          setState(nextState);
          setView("routines");
        }}
      />
    );
  }

  if (view === "routineConfirm" && pendingRoutine) {
    return (
      <RoutineConfirmView
        routine={pendingRoutine}
        onBack={() => setView("routines")}
        onDone={(nextState) => {
          setState(nextState);
          setPendingRoutine(null);
          setView("chat");
          setActionError(null);
        }}
      />
    );
  }

  if (view === "routines") {
    return (
      <RoutinesView
        routines={state.routines}
        running={state.running}
        onBack={() => setView("chat")}
        onNew={() => {
          setEditingRoutine(null);
          setView("routineEdit");
        }}
        onEdit={(routine) => {
          setEditingRoutine(routine);
          setView("routineEdit");
        }}
        onRun={(routine) => {
          setPendingRoutine(routine);
          setView("routineConfirm");
        }}
        onState={setState}
      />
    );
  }

  if (view === "settings") {
    return (
      <SettingsView
        settings={state.settings}
        onBack={() => setView("chat")}
        onSaved={(nextState) => {
          setState(nextState);
          setView("chat");
          setActionError(null);
        }}
      />
    );
  }

  return (
    <>
      <PanelSection title="Conversation">
        <PanelSectionRow>
          <div style={{ fontSize: 12, color: state.vibeAvailable ? "#8bc34a" : "#ffb700" }}>
            {state.running
              ? state.stopping ? "Arrêt en cours…" : "Vibe travaille…"
              : state.vibeAvailable
                ? state.vibeVersion ?? "Vibe prêt"
                : "Vibe CLI non disponible"}
          </div>
        </PanelSectionRow>
        <AuthPanel state={state} onState={setState} />
        {!state.vibeAvailable && (
          <PanelSectionRow>
            <div style={{ fontSize: 12, lineHeight: 1.4 }}>
              {state.vibeError ?? "Vérifiez l’installation de Vibe CLI."}
              <br />
              Vous pouvez aussi lancer `vibe --setup` dans un terminal en mode Bureau.
            </div>
          </PanelSectionRow>
        )}
        <PanelSectionRow>
          <div
            tabIndex={0}
            style={{
              width: "100%",
              maxHeight: 260,
              minHeight: 80,
              overflowY: "auto",
              padding: 8,
              boxSizing: "border-box",
              background: "rgba(0, 0, 0, 0.25)",
              borderRadius: 4,
            }}
          >
            {state.messages.length === 0 ? (
              <div style={{ opacity: 0.7, fontSize: 12 }}>Posez une question à Vibe ou lancez une routine.</div>
            ) : state.messages.map((message) => (
              <div
                key={message.id}
                style={{
                  marginBottom: 8,
                  padding: 8,
                  borderRadius: 4,
                  background: message.role === "user" ? "rgba(82, 128, 255, 0.25)" : "rgba(255, 255, 255, 0.08)",
                  color: message.error ? "#ff6b6b" : undefined,
                  fontSize: 12,
                  lineHeight: 1.45,
                  whiteSpace: "pre-wrap",
                  overflowWrap: "anywhere",
                  userSelect: "text",
                }}
              >
                <strong>
                  {message.routineName
                    ? `${message.role === "user" ? "Routine" : "Vibe"} · ${message.routineName}`
                    : message.role === "user" ? "Vous" : "Vibe"}
                </strong>
                <div>{message.content}</div>
              </div>
            ))}
          </div>
        </PanelSectionRow>
        <TextField
          label="Message"
          placeholder="Ex. Résume ce projet"
          value={prompt}
          disabled={state.running}
          onChange={(event) => setPrompt(event.target.value)}
        />
        <PanelSectionRow>
          <ButtonItem
            layout="below"
            onClick={send}
            disabled={!prompt.trim() || state.running || !state.vibeAvailable}
          >
            Envoyer
          </ButtonItem>
        </PanelSectionRow>
        {state.running && (
          <PanelSectionRow>
            <ButtonItem layout="below" onClick={stop} disabled={state.stopping}>
              {state.stopping ? "Arrêt…" : "Arrêter"}
            </ButtonItem>
          </PanelSectionRow>
        )}
        <ToggleField
          label="Reprendre la session"
          description={!continueSession
            ? "Chaque message démarrera une nouvelle session et effacera l’historique local."
            : state.sessionId
              ? "Le prochain message utilisera le contexte Vibe existant."
              : "La première requête créera une session."}
          checked={continueSession}
          disabled={state.running}
          onChange={setContinueSession}
        />
        {actionError && (
          <PanelSectionRow>
            <div style={{ color: "#ff6b6b", fontSize: 12, whiteSpace: "pre-wrap" }}>{actionError}</div>
          </PanelSectionRow>
        )}
      </PanelSection>
      <PanelSection title="Actions">
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={newSession} disabled={state.running}>Nouvelle session</ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => setView("routines")} disabled={state.running}>Routines</ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => setView("settings")} disabled={state.running}>Paramètres</ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={refreshVibe} disabled={state.running}>Revérifier Vibe CLI</ButtonItem>
        </PanelSectionRow>
      </PanelSection>
    </>
  );
}

export default definePlugin(() => {
  return {
    name: "Vibe CLI",
    titleView: <div>Vibe CLI pour Steam Deck</div>,
    content: <Content />,
    icon: <FaRobot />,
  };
});
