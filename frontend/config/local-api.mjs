export const DEFAULT_STOCK_EXPERT_API_PORT = 18765;
export const DEFAULT_STOCK_EXPERT_UI_PORT = 5173;

function resolvePort(environment, name, defaultPort) {
  const configured = environment[name]?.trim();
  if (!configured) return String(defaultPort);

  const port = Number(configured);
  if (!/^\d+$/.test(configured) || port < 1 || port > 65535) {
    throw new Error(`${name} must be an integer between 1 and 65535`);
  }
  return String(port);
}

export function resolveStockExpertApiPort(environment = process.env) {
  return resolvePort(environment, "STOCK_EXPERT_API_PORT", DEFAULT_STOCK_EXPERT_API_PORT);
}

// The API accepts this port in Host and Origin, so both servers must read it.
export function resolveStockExpertUiPort(environment = process.env) {
  return resolvePort(environment, "STOCK_EXPERT_UI_PORT", DEFAULT_STOCK_EXPERT_UI_PORT);
}
