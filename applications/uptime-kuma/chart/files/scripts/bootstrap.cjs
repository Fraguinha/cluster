const { io } = require("socket.io-client");

const KUMA_URL = process.env.UPTIME_KUMA_URL;
const USERNAME = process.env.UPTIME_KUMA_USERNAME;
const PASSWORD = process.env.UPTIME_KUMA_PASSWORD;
const NTFY_TOKEN = process.env.NTFY_TOKEN;
const NTFY_SERVER_URL = process.env.NTFY_SERVER_URL;
const NTFY_TOPIC = process.env.NTFY_TOPIC;
const NTFY_PRIORITY = Number(process.env.NTFY_PRIORITY);
const NTFY_PRIORITY_DOWN = Number(process.env.NTFY_PRIORITY_DOWN);
const NOTIFICATION_NAME = process.env.NOTIFICATION_NAME;
const RETRY_TIMEOUT_MS = 300000;
const RETRY_INTERVAL_MS = 2000;

const sleep = (ms) => new Promise((resolve) => setTimeout(resolve, ms));

async function waitForKuma() {
  const deadline = Date.now() + RETRY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${KUMA_URL}/api/entry-page`);
      if (response.ok) {
        const body = await response.json();
        if (body.type !== "setup-database") {
          return;
        }
      }
    } catch {
      // retry
    }
    await sleep(RETRY_INTERVAL_MS);
  }
  throw new Error(`Timed out waiting for Uptime Kuma at ${KUMA_URL}`);
}

async function waitForNtfy() {
  const deadline = Date.now() + RETRY_TIMEOUT_MS;
  while (Date.now() < deadline) {
    try {
      const response = await fetch(`${NTFY_SERVER_URL}/v1/health`);
      if (response.ok) {
        return;
      }
    } catch {
      // retry
    }
    await sleep(RETRY_INTERVAL_MS);
  }
  throw new Error(`Timed out waiting for ntfy at ${NTFY_SERVER_URL}`);
}

function connect() {
  return new Promise((resolve, reject) => {
    const socket = io(KUMA_URL, {
      transports: ["websocket"],
      reconnection: false,
      timeout: 10000,
      forceNew: true,
    });
    let timer;
    const cleanup = () => {
      clearTimeout(timer);
      socket.off("connect", onConnect);
      socket.off("connect_error", onError);
    };
    const onConnect = () => {
      cleanup();
      resolve(socket);
    };
    const onError = (error) => {
      cleanup();
      socket.close();
      reject(error);
    };
    timer = setTimeout(() => {
      cleanup();
      socket.close();
      reject(new Error("Timed out connecting to Uptime Kuma socket"));
    }, 15000);
    socket.once("connect", onConnect);
    socket.once("connect_error", onError);
  });
}

function emit(socket, event, ...args) {
  return new Promise((resolve) => {
    socket.emit(event, ...args, (result) => resolve(result));
  });
}

async function saveNotification(socket, notifications) {
  const notification = {
    name: NOTIFICATION_NAME,
    type: "ntfy",
    active: true,
    isDefault: true,
    applyExisting: false,
    ntfyserverurl: NTFY_SERVER_URL,
    ntfytopic: NTFY_TOPIC,
    ntfyPriority: NTFY_PRIORITY,
    ntfyPriorityDown: NTFY_PRIORITY_DOWN,
    ntfyAuthenticationMethod: "accessToken",
    ntfyaccesstoken: NTFY_TOKEN,
    ntfyusername: "",
    ntfypassword: "",
    ntfyIcon: "",
    ntfyCall: "",
    ntfyUseTemplate: false,
    ntfyCustomTitle: "",
    ntfyCustomMessage: "",
  };
  const existing = notifications.find((item) => item.name === NOTIFICATION_NAME);
  const result = await emit(socket, "addNotification", notification, existing ? existing.id : null);
  if (!result || !result.ok) {
    throw new Error(`Failed to save ntfy notification: ${result && result.msg}`);
  }
  console.log(`${existing ? "Updated" : "Created"} ntfy notification "${NOTIFICATION_NAME}"`);
  return notification;
}

async function testNotification(socket, notification) {
  const deadline = Date.now() + 60000;
  let lastError = "no response";
  while (Date.now() < deadline) {
    const result = await emit(socket, "testNotification", notification);
    if (result && result.ok) {
      console.log("ntfy test notification sent");
      return;
    }
    lastError = result && result.msg;
    await sleep(RETRY_INTERVAL_MS);
  }
  throw new Error(`Failed to send ntfy test notification: ${lastError}`);
}

async function main() {
  await waitForKuma();
  await waitForNtfy();
  const socket = await connect();
  try {
    let notifications = null;
    socket.on("notificationList", (list) => {
      notifications = list;
    });

    const needSetup = await emit(socket, "needSetup");
    if (needSetup) {
      const result = await emit(socket, "setup", USERNAME, PASSWORD);
      if (!result || !result.ok) {
        throw new Error(`Failed to create admin user: ${result && result.msg}`);
      }
      console.log(`Created admin user "${USERNAME}"`);
    }

    const login = await emit(socket, "login", { username: USERNAME, password: PASSWORD });
    if (!login || !login.ok) {
      const reason = login && (login.tokenRequired ? "2FA is enabled" : login.msg);
      throw new Error(`Failed to log in as "${USERNAME}": ${reason}`);
    }

    const deadline = Date.now() + 10000;
    while (notifications === null && Date.now() < deadline) {
      await sleep(100);
    }
    if (notifications === null) {
      throw new Error("Timed out waiting for the notification list");
    }

    const notification = await saveNotification(socket, notifications);
    await testNotification(socket, notification);
  } finally {
    socket.close();
  }
}

main().catch((error) => {
  console.error(error.message);
  process.exit(1);
});
