import {
  ButtonItem,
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

type ChatMessage = {
  id: string;
  role: "user" | "assistant";
  content: string;
  error: boolean;
  timestamp: string;
};

type PluginState = {
  settings: Settings;
  messages: ChatMessage[];
  sessionId: string | null;
  running: boolean;
  stopping: boolean;
  vibeAvailable: boolean;
  vibeVersion: string | null;
  vibeError: string | null;
};

type ActionResult = {
  ok: boolean;
  error?: string;
  state: PluginState;
};

const getState = callable<[], PluginState>("get_state");
const checkVibe = callable<[], ActionResult>("check_vibe");
const saveSettings = callable<[Settings], ActionResult>("save_settings");
const startPrompt = callable<[string, boolean], ActionResult>("start_prompt");
const stopPrompt = callable<[], ActionResult>("stop_prompt");
const clearHistory = callable<[], ActionResult>("clear_history");

function errorMessage(error: unknown) {
  return error instanceof Error ? error.message : String(error);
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

  const update = <K extends keyof Settings>(key: K, value: Settings[K]) => {
    setDraft((current) => ({ ...current, [key]: value }));
  };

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
    <PanelSection title="Paramètres Vibe">
      <TextField
        label="Chemin de Vibe CLI"
        description="Commande dans le PATH ou chemin absolu, par exemple /home/deck/.local/bin/vibe"
        value={draft.vibePath}
        onChange={(event) => update("vibePath", event.target.value)}
      />
      <TextField
        label="Dossier de travail"
        description="Projet dans lequel Vibe doit travailler"
        value={draft.workdir}
        onChange={(event) => update("workdir", event.target.value)}
      />
      <SliderField
        label="Tours maximum"
        value={draft.maxTurns}
        min={1}
        max={20}
        step={1}
        showValue
        editableValue
        valueSuffix=" tours"
        onChange={(value) => update("maxTurns", value)}
      />
      <SliderField
        label="Budget maximum par requête"
        value={draft.maxPrice}
        min={0.05}
        max={5}
        step={0.05}
        showValue
        editableValue
        valueSuffix=" $"
        onChange={(value) => update("maxPrice", value)}
      />
      <SliderField
        label="Délai maximum"
        value={draft.timeoutSeconds}
        min={30}
        max={900}
        step={30}
        showValue
        editableValue
        valueSuffix=" s"
        onChange={(value) => update("timeoutSeconds", value)}
      />
      <TextField
        label="Outils autorisés"
        description="Vide = aucun outil. Exemples: read_file, grep ou bash*. Séparez les motifs par des virgules."
        value={draft.enabledTools}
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
        checked={draft.trustWorkdir}
        onChange={(value) => update("trustWorkdir", value)}
      />
      {error && <PanelSectionRow><div style={{ color: "#ff6b6b" }}>{error}</div></PanelSectionRow>}
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={save} disabled={saving}>
          {saving ? "Enregistrement…" : "Enregistrer"}
        </ButtonItem>
      </PanelSectionRow>
      <PanelSectionRow>
        <ButtonItem layout="below" onClick={onBack} disabled={saving}>
          Retour
        </ButtonItem>
      </PanelSectionRow>
    </PanelSection>
  );
}

function Content() {
  const [state, setState] = useState<PluginState | null>(null);
  const [prompt, setPrompt] = useState("");
  const [continueSession, setContinueSession] = useState(true);
  const [showSettings, setShowSettings] = useState(false);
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

  if (showSettings) {
    return (
      <SettingsView
        settings={state.settings}
        onBack={() => setShowSettings(false)}
        onSaved={(nextState) => {
          setState(nextState);
          setShowSettings(false);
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
        {!state.vibeAvailable && (
          <PanelSectionRow>
            <div style={{ fontSize: 12, lineHeight: 1.4 }}>
              {state.vibeError ?? "Vérifiez l’installation de Vibe CLI."}
              <br />
              Lancez `vibe --setup` dans un terminal en mode Bureau, puis ajustez le chemin dans les paramètres.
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
              <div style={{ opacity: 0.7, fontSize: 12 }}>Posez une question à Vibe.</div>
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
                <strong>{message.role === "user" ? "Vous" : "Vibe"}</strong>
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
          <ButtonItem layout="below" onClick={newSession} disabled={state.running}>
            Nouvelle session
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={() => setShowSettings(true)} disabled={state.running}>
            Paramètres
          </ButtonItem>
        </PanelSectionRow>
        <PanelSectionRow>
          <ButtonItem layout="below" onClick={refreshVibe} disabled={state.running}>
            Revérifier Vibe CLI
          </ButtonItem>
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
