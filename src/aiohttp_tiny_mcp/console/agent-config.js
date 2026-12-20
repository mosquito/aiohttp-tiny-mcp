"use strict";

// The form of the resources that each agent gets by default. Antigravity gets
// each feature through tools. Native resource support is not confirmed for
// Copilot, thus it gets the tools too.
function agentResourceDefaults(agent) {
  return ['antigravity', 'copilot'].includes(agent) ? ['tool'] : ['native'];
}

// The forms of the prompts that each agent gets by default.
// Codex and Pi have native resources and no native prompts, thus they read
// prompt addresses. Antigravity gets the prompt tools only. Native prompts are
// not confirmed for Copilot CLI, thus Copilot gets the tools and keeps the
// native form.
function agentPromptDefaults(agent) {
  if (['codex', 'pi'].includes(agent)) return ['resource'];
  if (agent === 'antigravity') return ['tool'];
  return agent === 'copilot' ? ['tool', 'native'] : ['native'];
}

// The form of the extensions that each agent gets by default. An empty value
// leaves the choice to the server, which follows the declaration of the client.
// Antigravity and Pi have no native extensions, thus they get the extensions as
// core features. Copilot CLI declares an extension that it is not known to
// handle, thus Copilot gets the same.
function agentExtensionsDefault(agent) {
  return ['antigravity', 'copilot', 'pi'].includes(agent) ? 'core' : '';
}

function agentConfigurations({endpoint, name = 'mcp', headers = {}, level = 'user',
  resourceTools = true, toolMode, resourceModes, promptModes, extensions} = {}) {
  if (!['project', 'user'].includes(level)) {
    throw new Error('Choose Project or User configuration level.');
  }
  if (typeof name !== 'string' || !/^[A-Za-z0-9_-]{1,64}$/.test(name)) {
    throw new Error('Use 1–64 letters, numbers, underscores, or hyphens for the server name.');
  }
  const controls = /[\x00-\x1f\x7f]/;
  const loneSurrogate = /[\uD800-\uDBFF](?![\uDC00-\uDFFF])|(?:^|[^\uD800-\uDBFF])[\uDC00-\uDFFF]/;
  if (typeof endpoint !== 'string' || controls.test(endpoint) || loneSurrogate.test(endpoint)
      || endpoint !== endpoint.trim() || !/^https?:\/\//i.test(endpoint)) {
    throw new Error('Enter an absolute HTTP or HTTPS endpoint URL.');
  }
  let url;
  try {
    url = new URL(endpoint);
  } catch {
    throw new Error('Enter a valid endpoint URL.');
  }
  if (url.username || url.password || endpoint.includes('#')) {
    throw new Error('The endpoint URL must not contain credentials or a fragment.');
  }
  if (!headers || typeof headers !== 'object' || Array.isArray(headers)) {
    throw new Error('Headers must be an object.');
  }
  const entries = Object.entries(headers);
  for (const [key, value] of entries) {
    if (!/^[!#$%&'*+\-.^_`|~0-9A-Za-z]+$/.test(key)
        || typeof value !== 'string' || controls.test(value) || loneSurrogate.test(value)) {
      throw new Error('Use valid HTTP header names and values without control characters.');
    }
  }
  const credentials = entries.length ? {headers: Object.fromEntries(entries)} : {};
  const withResources = (modes, prompts) => {
    if (toolMode !== undefined && !['', 'code', 'native'].includes(toolMode)) {
      throw new Error('Select a tool interface.');
    }
    if (!Array.isArray(modes) || !modes.length || modes.some(mode => !['tool', 'native', 'code'].includes(mode))) {
      throw new Error('Select at least one resource interface.');
    }
    if (!Array.isArray(prompts) || !prompts.length
        || prompts.some(mode => !['native', 'resource', 'tool', 'code'].includes(mode))) {
      throw new Error('Select at least one prompt interface.');
    }
    const queryStart = endpoint.indexOf('?');
    const base = queryStart === -1 ? endpoint : endpoint.slice(0, queryStart);
    const parameters = queryStart === -1 ? [] : endpoint.slice(queryStart + 1).split('&')
      .filter(parameter => {
        const pair = new URLSearchParams(parameter);
        if (toolMode !== undefined && pair.has('tools')) return false;
        return parameter && (!resourceTools || (!pair.has('resources') && !pair.has('prompts')));
      });
    if (toolMode) parameters.push(`tools=${toolMode}`);
    if (resourceTools) {
      if (toolMode === 'native' && (modes.includes('code') || prompts.includes('code'))) {
        throw new Error('Select Code Mode in Tools to use it for resources or prompts.');
      }
      // The native form alone is the default.
      const resources = ['tool', 'code', 'native'].filter(mode => modes.includes(mode));
      if (resources.join() !== 'native') parameters.push(...resources.map(mode => `resources=${mode}`));
      const forms = ['resource', 'tool', 'code', 'native'].filter(mode => prompts.includes(mode));
      if (forms.join() !== 'native') parameters.push(...forms.map(mode => `prompts=${mode}`));
    }
    return parameters.length ? `${base}?${parameters.join('&')}` : base;
  };
  const withExtensions = (address, mode) => {
    if (!['', 'native', 'core'].includes(mode)) {
      throw new Error('Select native, core, or no form for the extensions.');
    }
    const queryStart = address.indexOf('?');
    const base = queryStart === -1 ? address : address.slice(0, queryStart);
    const parameters = queryStart === -1 ? [] : address.slice(queryStart + 1).split('&')
      .filter(parameter => parameter && !new URLSearchParams(parameter).has('extensions'));
    if (mode) parameters.push(`extensions=${mode}`);
    return parameters.length ? `${base}?${parameters.join('&')}` : base;
  };
  const endpointFor = agent => {
    const address = !resourceTools && toolMode === undefined ? endpoint : withResources(
      resourceModes === undefined ? agentResourceDefaults(agent) : resourceModes,
      promptModes === undefined ? agentPromptDefaults(agent) : promptModes);
    // An explicit choice replaces the `extensions` value of the address. Without
    // one, the default of the agent applies, and an empty default keeps the address.
    if (extensions !== undefined) return withExtensions(address, extensions);
    const preset = agentExtensionsDefault(agent);
    return preset ? withExtensions(address, preset) : address;
  };
  const server = agent => ({url: endpointFor(agent), ...credentials});
  const json = value => JSON.stringify(value, null, 2);
  const named = value => ({mcpServers: {[name]: value}});
  const merge = 'Create the file if it does not exist. Merge this server entry with existing settings.';
  const userLevel = level === 'user';
  const file = (projectPath, userPath) => {
    const target = userLevel ? userPath : projectPath;
    const location = userLevel ? 'your home directory for all your projects' : 'your project root';
    return {target, instructions: `Add the configuration below to ${target} in ${location}. ${merge}`};
  };
  const signIn = entries.length || url.searchParams.has('token')
    ? '' : ' If the server requires OAuth, sign in from the agent.';
  const tomlHeaders = entries.length
    ? '\nhttp_headers = { ' + entries.map(([key, value]) =>
      `${JSON.stringify(key)} = ${JSON.stringify(value)}`).join(', ') + ' }' : '';
  const remote = {type: 'remote', ...server('opencode')};
  if (entries.length || url.searchParams.has('token')) remote.oauth = false;
  return [
    {
      id: 'mcp-json', label: 'Claude Code',
      ...file('.mcp.json', '~/.claude.json'),
      code: json(named({type: 'http', ...server('mcp-json')})), language: 'json',
      verify: (userLevel ? 'Start Claude Code and open /mcp.'
        : 'Start Claude Code in this project, approve the server, and open /mcp.') + signIn,
      link: `https://code.claude.com/docs/en/mcp#${level}-scope`,
    },
    {
      id: 'codex', label: 'Codex',
      ...file('.codex/config.toml', '~/.codex/config.toml'),
      code: `[mcp_servers.${JSON.stringify(name)}]\nurl = ${JSON.stringify(endpointFor('codex'))}${tomlHeaders}\n`,
      language: 'toml',
      verify: (userLevel ? '' : 'Trust this project in Codex first. ')
        + 'Run codex mcp list to check the server.'
        + (signIn ? ` For OAuth, run codex mcp login ${name}.` : ''),
      link: 'https://learn.chatgpt.com/docs/extend/mcp?surface=cli',
    },
    {
      id: 'cursor', label: 'Cursor',
      ...file('.cursor/mcp.json', '~/.cursor/mcp.json'),
      code: json(named(server('cursor'))), language: 'json',
      verify: 'Open Cursor Settings → Tools & MCP and check the server.' + signIn,
      link: 'https://cursor.com/docs/mcp',
    },
    {
      id: 'copilot', label: 'GitHub Copilot',
      ...file('.mcp.json', '~/.copilot/mcp-config.json'),
      code: json(named({type: 'http', ...server('copilot'), tools: ['*']})), language: 'json',
      verify: 'In VS Code, run MCP: List Servers and start the server.' + signIn,
      link: 'https://code.visualstudio.com/docs/agents/reference/mcp-configuration',
    },
    {
      id: 'gemini', label: 'Gemini CLI',
      ...file('.gemini/settings.json', '~/.gemini/settings.json'),
      code: json(named({httpUrl: endpointFor('gemini'), ...credentials})), language: 'json',
      verify: (userLevel ? 'Start Gemini CLI and open /mcp.'
        : 'Start Gemini CLI in this project and open /mcp.') + signIn,
      link: 'https://geminicli.com/docs/tools/mcp-server/',
    },
    {
      id: 'pi', label: 'Pi',
      ...file('.pi/mcp.json', '~/.pi/agent/mcp.json'),
      code: json(named(server('pi'))), language: 'json',
      verify: (userLevel ? 'Start Pi and open /mcp.'
        : 'Trust this project in Pi, then open /mcp.') + signIn,
      link: 'https://docs.pi.dev/latest/mcp',
    },
    {
      id: 'antigravity', label: 'Antigravity',
      ...file('.agents/mcp_config.json', '~/.gemini/config/mcp_config.json'),
      code: json(named({serverUrl: endpointFor('antigravity'), ...credentials})), language: 'json',
      verify: 'Open MCP Servers in Antigravity, or run /mcp in Antigravity CLI.' + signIn,
      link: 'https://antigravity.google/docs/mcp',
    },
    {
      id: 'opencode', label: 'OpenCode V2',
      ...file('opencode.json', '~/.config/opencode/opencode.json'),
      code: json({$schema: 'https://opencode.ai/config.json', mcp: {servers: {[name]: remote}}}),
      language: 'json',
      verify: 'Run opencode mcp list to check the server.' + signIn,
      link: 'https://opencode.ai/docs/mcp-servers/',
    },
  ];
}
