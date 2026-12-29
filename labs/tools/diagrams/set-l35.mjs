// Diagrams for lab 35. Exported functions return svgDoc(...) from ./lib.mjs; npm run diagrams writes them to assets/diagrams.
import { box, zone, pill, arrow, text, label, list, icon, svgDoc } from './lib.mjs';

export const toolboxObo = () => svgDoc('toolbox-obo', {
  title: 'A Foundry agent reads and writes SharePoint as the signed-in user through its toolbox, AI Gateway, and a Connector Namespace',
  desc: 'You chat with a prompt agent with the Microsoft Copilot harness in the Foundry playground or from chat.py, with token 1, for Foundry. The agent calls its toolbox. The toolbox\'s OAuth identity passthrough connection signs you in to AI Gateway as the toolbox app, keeps your token 2, and calls the gateway\'s sharepoint-docs MCP server with it. The gateway checks your AI Gateway Tools User role, then exchanges token 2 on behalf of you with Microsoft Entra ID: it signs in as the token exchange app with the assertion of its managed identity, token 4, and gets token 5, for Azure API Connections. The SharePoint MCP server of the Connector Namespace accepts the token only when its access policies list both the token exchange app and you, then lists, reads, and creates documents with your own SharePoint connection, so you are the author. You sign in once to each: the toolbox, then SharePoint, which returns -32001 with a consent link until you do.',
  h: 470,
  body: () => {
    let o = zone(16, 20, 192, 416, 'You', { ic: 'user', tone: 'azure' });
    o += box(28, 56, 168, 68, { t: 'Playground', s: 'or chat.py', s2: 'signed in as you', icon: 'user', tone: 'azure' });
    o += text(28, 176, 'YOUR ACCESS', 'dg-cap');
    o += list(28, 200, ['Foundry User', 'Tools User', 'SharePoint site'], { tone: 'azure', gap: 22 });
    o += box(28, 348, 168, 68, { t: 'Consent pages', s: 'toolbox, once', s2: 'SharePoint, once', icon: 'globe', tone: 'azure' });

    o += zone(224, 20, 226, 220, 'Microsoft Foundry', { ic: 'cloud', tone: 'cyan' });
    o += box(236, 56, 202, 68, { t: 'Prompt agent', s: 'Copilot harness', s2: 'gpt-5-mini', icon: 'agent', tone: 'cyan', mono: true });
    o += box(236, 156, 202, 68, { t: 'Toolbox', s: 'OAuth passthrough', s2: 'keeps your token', icon: 'toolbox', tone: 'cyan', accent: true });
    o += arrow('M334 124 V152', { tone: 'cyan' });

    o += arrow('M196 90 H232', { tone: 'azure' });
    o += label(214, 80, 'chat');

    o += zone(466, 20, 226, 220, 'AI Gateway', { gw: true, ic: 'sparkle' });
    o += box(478, 56, 202, 68, { t: 'sharepoint-docs', s: 'Tools User role', s2: 'MCP 2025-06-18', icon: 'shield', tone: 'magenta', accent: true, mono: true });
    o += box(478, 156, 202, 68, { t: 'Token exchange', s: 'on behalf of you', s2: 'managed identity', icon: 'key', tone: 'violet', accent: true });
    o += arrow('M580 124 V152', { tone: 'magenta' });

    o += arrow('M438 190 C456 190 456 90 474 90', { tone: 'magenta' });
    o += label(456, 140, 'token 2');

    o += zone(708, 20, 236, 416, 'Connector Namespace', { ic: 'plug', tone: 'amber' });
    o += box(720, 56, 212, 68, { t: 'SharePoint MCP', s: 'per-user connections', s2: 'policies: app and user', icon: 'tools', tone: 'amber' });
    o += box(720, 236, 212, 68, { t: 'SharePoint Online', s: 'your connection', s2: 'you are the author', icon: 'm365', tone: 'amber' });
    o += arrow('M780 124 V232', { tone: 'amber' });
    o += pill(866, 168, 'No consent: -32001', { tone: 'red', anchor: 'middle' });
    o += text(724, 344, 'TOOLS', 'dg-cap');
    o += list(724, 368, ['list_documents', 'read_document', 'create_document'], { tone: 'amber', gap: 22, cls: 'dg-m' });

    o += arrow('M680 190 C698 190 698 90 716 90', { tone: 'green' });
    o += label(698, 140, 'token 5');

    // The caption starts right of the toolbox's dashed arrows, which would cross it at the usual position.
    o += zone(224, 262, 468, 174, '', { tone: 'green' });
    o += `<g class="tn-green">${icon('key', 362, 272, 16)}${text(384, 285, 'MICROSOFT ENTRA ID', 'dg-cap')}</g>`;
    o += box(240, 292, 196, 64, { t: 'Toolbox app', s: 'client secret', s2: 'Data.All consent', icon: 'key', tone: 'green', accent: true });
    o += box(470, 292, 210, 64, { t: 'Token exchange app', s: 'no client secret', s2: 'Runtime.All consent', icon: 'key', tone: 'green', accent: true });
    o += list(240, 382, ['1 · for Foundry', '2 · for AI Gateway'], { tone: 'green', gap: 20 });
    o += list(470, 382, ['3 · federation token', '4 · identity assertion', '5 · for API Connections'], { tone: 'green', gap: 20 });

    o += arrow('M290 224 V288', { tone: 'cyan', dashed: true });
    o += arrow('M350 292 V228', { tone: 'green', dashed: true });
    o += label(358, 252, 'token 2', { anchor: 'start' });
    o += arrow('M550 224 V288', { tone: 'violet', dashed: true });
    o += arrow('M630 292 V228', { tone: 'green', dashed: true });
    o += label(542, 252, 'token 2 + 4', { anchor: 'end' });
    o += label(638, 252, 'token 5', { anchor: 'start' });

    o += arrow('M196 382 H216 V190 H232', { tone: 'azure', dashed: true });
    o += arrow('M112 416 V452 H900 V308', { tone: 'azure', dashed: true });
    o += label(460, 452, 'Sign in once to each: the toolbox, then SharePoint');
    return o;
  },
});
