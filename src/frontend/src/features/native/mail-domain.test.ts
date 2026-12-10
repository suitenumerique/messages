vi.mock("./platform", () => ({
  isNativePlatform: () => true,
}));
vi.mock("@capacitor/core", () => ({
  CapacitorCookies: { clearAllCookies: vi.fn() },
}));

const loadMailDomain = async (askMailDomain: string) => {
  vi.resetModules();
  vi.stubEnv("MOBILE_ASK_MAIL_DOMAIN", askMailDomain);
  return import("./mail-domain");
};

const configResponse = (config: Record<string, unknown>) => ({
  ok: true,
  status: 200,
  json: () => Promise.resolve(config),
});

beforeEach(() => {
  localStorage.clear();
});

afterEach(() => {
  vi.unstubAllEnvs();
  vi.unstubAllGlobals();
});

describe("candidateOrigins", () => {
  it("tries the mail. host first for a bare domain or an email address", async () => {
    const { candidateOrigins } = await loadMailDomain("True");

    expect(candidateOrigins(" Example.Org ")).toEqual([
      "https://mail.example.org",
      "https://example.org",
    ]);
    expect(candidateOrigins("jane@example.org")).toEqual([
      "https://mail.example.org",
      "https://example.org",
    ]);
  });

  it("takes a mail. host or a URL as is", async () => {
    const { candidateOrigins } = await loadMailDomain("True");

    expect(candidateOrigins("mail.example.com")).toEqual(["https://mail.example.com"]);
    expect(candidateOrigins("http://localhost:8901/some/path")).toEqual([
      "http://localhost:8901",
    ]);
  });

  it("rejects input that is no domain", async () => {
    const { candidateOrigins } = await loadMailDomain("True");

    expect(candidateOrigins("jane")).toEqual([]);
  });
});

describe("findApiOrigin", () => {
  it("returns the first candidate whose /config/ is a Messages one", async () => {
    const { findApiOrigin } = await loadMailDomain("True");
    const fetchMock = vi.fn((url: string) =>
      Promise.resolve(
        url.startsWith("https://mail.")
          ? { ok: false, status: 404 }
          : configResponse({ MAX_RECIPIENTS_PER_MESSAGE: 100 }),
      ),
    );
    vi.stubGlobal("fetch", fetchMock);

    expect(await findApiOrigin("example.com")).toBe("https://example.com");
    expect(fetchMock).toHaveBeenCalledWith("https://mail.example.com/api/v1.0/config/");
  });

  it("ignores another La Suite app answering the same path", async () => {
    const { findApiOrigin } = await loadMailDomain("True");
    vi.stubGlobal("fetch", vi.fn(() => Promise.resolve(configResponse({ LANGUAGES: [] }))));

    expect(await findApiOrigin("docs.example.com")).toBeNull();
  });

  it("treats an unreachable server as not found", async () => {
    const { findApiOrigin } = await loadMailDomain("True");
    vi.stubGlobal("fetch", vi.fn(() => Promise.reject(new TypeError("Failed to fetch"))));

    expect(await findApiOrigin("example.com")).toBeNull();
  });
});

describe("getChosenApiOrigin", () => {
  it("returns the chosen origin when asking", async () => {
    const { chooseApiOrigin, getChosenApiOrigin } = await loadMailDomain("True");

    chooseApiOrigin("https://mail.example.org");

    expect(getChosenApiOrigin()).toBe("https://mail.example.org");
  });

  it("ignores a stored origin when the build does not ask", async () => {
    const asking = await loadMailDomain("True");
    asking.chooseApiOrigin("https://mail.example.org");

    const regular = await loadMailDomain("False");

    expect(regular.getChosenApiOrigin()).toBeNull();
  });
});

describe("isAskingMailDomain", () => {
  it.each(["True", "true"])("asks for %s", async (value) => {
    const { isAskingMailDomain } = await loadMailDomain(value);

    expect(isAskingMailDomain()).toBe(true);
  });

  it.each(["False", "false", "1", ""])("does not ask for %j", async (value) => {
    const { isAskingMailDomain } = await loadMailDomain(value);

    expect(isAskingMailDomain()).toBe(false);
  });
});

describe("login hint", () => {
  it("keeps an email address for the next login, once", async () => {
    const { consumeLoginHint, rememberLoginHint } = await loadMailDomain("True");

    rememberLoginHint(" jane@example.org ");

    expect(consumeLoginHint()).toBe("jane@example.org");
    expect(consumeLoginHint()).toBeNull();
  });

  it("ignores a bare domain", async () => {
    const { consumeLoginHint, rememberLoginHint } = await loadMailDomain("True");

    rememberLoginHint("example.org");

    expect(consumeLoginHint()).toBeNull();
  });
});

describe("forgetApiOrigin", () => {
  it("drops everything the app kept for the old deployment", async () => {
    const { chooseApiOrigin, forgetApiOrigin, getChosenApiOrigin } =
      await loadMailDomain("True");
    const reload = vi.fn();
    vi.stubGlobal("location", { ...window.location, reload });
    chooseApiOrigin("https://mail.example.org");
    localStorage.setItem("messages_native-csrf-token", "csrf");
    localStorage.setItem("unrelated", "kept");

    await forgetApiOrigin();

    expect(getChosenApiOrigin()).toBeNull();
    expect(localStorage.getItem("messages_native-csrf-token")).toBeNull();
    expect(localStorage.getItem("unrelated")).toBe("kept");
    expect(reload).toHaveBeenCalled();
  });
});
