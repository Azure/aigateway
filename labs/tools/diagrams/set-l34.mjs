// Diagrams for lab 34. Exported functions return svgDoc(...) from ./lib.mjs; npm run diagrams writes them to assets/diagrams.
import { box, zone, pill, arrow, text, label, list, svgDoc } from './lib.mjs';

export const connectorObo = () => svgDoc('connector-obo', {
  title: 'A LangChain agent sends email as the signed-in user through AI Gateway and a Connector Namespace',
  desc: 'The LangChain agent signs in as you and sends token 1, for AI Gateway, to the gpt-5-mini alias and to the outlook-mail MCP server. The gateway checks your AI Gateway Tools User role, then exchanges the token with Microsoft Entra ID on behalf of you. It signs in as the token exchange app with its user-assigned managed identity, whose federated credential replaces a client secret, and gets token 4, for Azure API Connections with the Runtime.All scope. The Connector Namespace accepts the token only when its access policies list both the token exchange app and you, then the Office 365 Outlook connector sends the email from your mailbox with your own connection. The first call returns a consent link instead: you sign in once, and that creates your connection.',
  h: 450,
  body: () => {
    let o = zone(16, 20, 208, 384, 'Your app', { ic: 'terminal', tone: 'azure' });
    o += box(28, 60, 184, 80, { t: 'LangChain agent', s: 'signed in as you', s2: 'no key, no secret', icon: 'agent', tone: 'azure' });
    o += box(28, 316, 184, 64, { t: 'Consent page', s: 'once per user', icon: 'globe', tone: 'azure' });

    o += zone(236, 20, 432, 196, 'AI Gateway', { gw: true, ic: 'sparkle' });
    o += box(252, 58, 180, 56, { t: 'gpt-5-mini', s: 'Models User role', icon: 'models', tone: 'violet' });
    o += box(252, 126, 180, 72, { t: 'outlook-mail', s: 'Tools User role', s2: 'MCP 2025-06-18', icon: 'shield', tone: 'magenta', accent: true, mono: true });
    o += box(444, 126, 212, 72, { t: 'Exchange the token', s: 'on behalf of you', s2: 'with managed identity', icon: 'key', tone: 'violet', accent: true });
    o += arrow('M432 162 H440', { tone: 'magenta' });

    o += arrow('M212 86 H248', { tone: 'azure' });
    o += label(230, 76, 'chat');
    o += arrow('M212 116 C234 116 234 162 248 162', { tone: 'azure' });
    o += label(230, 196, 'token 1');

    o += zone(712, 20, 232, 384, 'Connector Namespace', { ic: 'plug', tone: 'amber' });
    o += box(724, 60, 208, 80, { t: 'Outlook MCP server', s: 'per-user connections', s2: 'policies: app and user', icon: 'tools', tone: 'amber' });
    o += box(724, 220, 208, 72, { t: 'Office 365 Outlook', s: 'your connection', s2: 'sends as you', icon: 'm365', tone: 'amber' });
    o += arrow('M772 140 V216', { tone: 'amber' });
    o += pill(860, 180, 'No consent: -32001', { tone: 'red', anchor: 'middle' });

    o += arrow('M656 150 C690 150 690 100 720 100', { tone: 'green' });
    o += label(688, 86, 'token 4');

    o += zone(236, 240, 432, 164, 'Microsoft Entra ID', { ic: 'key', tone: 'green' });
    o += text(252, 284, 'TOKENS', 'dg-cap');
    o += list(252, 308, ['1 · for AI Gateway', '2 · federation token', '3 · identity assertion', '4 · for API Connections'], { tone: 'green', gap: 22 });
    o += box(444, 284, 212, 80, { t: 'Token exchange app', s: 'no client secret', s2: 'Runtime.All consent', icon: 'key', tone: 'green', accent: true });

    o += arrow('M508 198 V280', { tone: 'violet', dashed: true });
    o += arrow('M600 284 V202', { tone: 'green', dashed: true });
    o += label(500, 228, 'token 1 + assertion', { anchor: 'end' });
    o += label(608, 228, 'token 4', { anchor: 'start' });

    o += arrow('M120 380 V428 H828 V296', { tone: 'azure', dashed: true });
    o += label(474, 428, 'Sign in once: creates your connection');
    return o;
  },
});
