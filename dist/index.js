const manifest = { name: "WinBox 盖世助手" };
const API_VERSION = 2;
const internalAPI = window.__DECKY_SECRET_INTERNALS_DO_NOT_USE_OR_YOU_WILL_BE_FIRED_deckyLoaderAPIInit;
if (!internalAPI) {
  throw new Error("[@decky/api]: Decky Loader API not initialized.");
}

let api;
try {
  api = internalAPI.connect(API_VERSION, manifest.name);
} catch {
  api = internalAPI.connect(1, manifest.name);
}

const React = window.SP_REACT;
const h = React.createElement;
const { useState, useEffect, useCallback } = React;
const DFL = window.DFL;

const WINBOX_ROUTE = "/winbox";

const rpc = {
  getSettings: api.callable("get_settings"),
  saveSettings: api.callable("save_settings"),
  scanArchives: api.callable("scan_archives"),
  startExtract: api.callable("start_extract"),
  getExtractStatus: api.callable("get_extract_status"),
  listGames: api.callable("list_games"),
  findExistingShortcuts: api.callable("find_existing_shortcuts"),
  saveGameMeta: api.callable("save_game_meta"),
  listProtons: api.callable("list_protons"),
  runInPrefix: api.callable("run_in_prefix"),
  deleteGame: api.callable("delete_game"),
};

function notify(title, body) {
  try {
    api.toaster.toast({ title, body });
  } catch (e) {
    console.log("[WinBox]", title, body);
  }
}

function formatBytes(bytes) {
  if (!bytes || bytes <= 0) return "0 B";
  const units = ["B", "KB", "MB", "GB", "TB"];
  let idx = 0;
  let val = bytes;
  while (val >= 1024 && idx < units.length - 1) {
    val /= 1024;
    idx++;
  }
  return `${val.toFixed(idx >= 2 ? 2 : 0)} ${units[idx]}`;
}

async function importOrUpdateGame(game, exePath, startDir, protonTool, launchOptions) {
  const apps = window.SteamClient && window.SteamClient.Apps;
  if (!apps || !apps.AddShortcut) {
    throw new Error("当前环境无法调用 SteamClient.Apps");
  }
  const name = game.meta.name || game.folderName;
  const proton = protonTool || "proton_experimental";
  const opts = launchOptions || "";

  // Check Steam shortcuts.vdf for existing entries to prevent duplicates
  const existing = (await rpc.findExistingShortcuts(exePath, game.gameDir)) || [];
  let appId = 0;
  let wasExisting = false;

  if (existing.length > 0 && existing[0].appId) {
    appId = existing[0].appId;
    wasExisting = true;
  } else {
    appId = await apps.AddShortcut(name, exePath, startDir, opts);
    if (!appId) {
      throw new Error("AddShortcut 未返回有效的 AppID");
    }
  }

  // Ensure display name is the clean game name (not "Game.exe")
  if (apps.SetShortcutName) {
    try {
      apps.SetShortcutName(appId, name);
    } catch (_) {}
  }
  if (apps.SpecifyCompatTool && proton) {
    apps.SpecifyCompatTool(appId, proton);
  }
  if (apps.SetAppLaunchOptions && opts) {
    apps.SetAppLaunchOptions(appId, opts);
  }

  await rpc.saveGameMeta(game.gameDir, {
    name,
    exe: exePath,
    startDir,
    appId,
    protonTool: proton,
    launchOptions: opts,
  });

  return { appId, wasExisting, duplicateCount: existing.length };
}

async function cleanupDuplicateShortcuts(game) {
  const apps = window.SteamClient && window.SteamClient.Apps;
  if (!apps || !apps.RemoveShortcut) {
    throw new Error("当前环境不支持 RemoveShortcut");
  }
  const list = game.steamShortcuts || [];
  if (list.length <= 1) {
    return 0;
  }
  const keep = list[0];
  let removed = 0;
  for (let i = 1; i < list.length; i++) {
    if (list[i].appId && list[i].appId !== keep.appId) {
      try {
        await apps.RemoveShortcut(list[i].appId);
        removed++;
      } catch (_) {}
    }
  }
  if (apps.SetShortcutName && keep.appId) {
    try {
      apps.SetShortcutName(keep.appId, game.meta.name || game.folderName);
    } catch (_) {}
  }
  await rpc.saveGameMeta(game.gameDir, { appId: keep.appId });
  return removed;
}

function QuickPanel() {
  const [archives, setArchives] = useState([]);
  const [games, setGames] = useState([]);
  const [extractState, setExtractState] = useState({ status: "idle", progress: 0, message: "" });
  const [busyId, setBusyId] = useState("");

  const refresh = useCallback(async () => {
    try {
      const [archList, gameList, st] = await Promise.all([
        rpc.scanArchives(null),
        rpc.listGames(),
        rpc.getExtractStatus(),
      ]);
      setArchives(archList || []);
      setGames(gameList || []);
      setExtractState(st || { status: "idle", progress: 0, message: "" });
    } catch (e) {
      console.error("[WinBox] refresh failed", e);
    }
  }, []);

  useEffect(() => {
    refresh();
  }, [refresh]);

  useEffect(() => {
    if (extractState.status !== "running") return;
    const timer = setInterval(async () => {
      try {
        const st = await rpc.getExtractStatus();
        setExtractState(st);
        if (st.status !== "running") {
          clearInterval(timer);
          await refresh();
          if (st.status === "done") {
            notify("WinBox 解压完成", `${st.gameName}: ${st.message}`);
          } else if (st.status === "error") {
            notify("WinBox 解压失败", st.message);
          }
        }
      } catch (_) {
        clearInterval(timer);
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [extractState.status, refresh]);

  const handleQuickImport = async (game) => {
    const exe = game.meta.exe || (game.exes[0] && game.exes[0].fullPath);
    const startDir = game.meta.startDir || (game.exes[0] && game.exes[0].startDir) || game.gameDir;
    if (!exe) {
      notify("WinBox", "未在该目录找到 .exe 可执行文件");
      return;
    }
    setBusyId(game.gameDir);
    try {
      const res = await importOrUpdateGame(
        game,
        exe,
        startDir,
        game.meta.protonTool || "proton_experimental",
        game.meta.launchOptions || ""
      );
      if (res.wasExisting) {
        notify("已跳过重复导入", `${game.meta.name} 已在 Steam 中，已同步名称与 Proton`);
      } else {
        notify("入库成功", `${game.meta.name} 已添加到 Steam 并启用 Proton`);
      }
      await refresh();
    } catch (e) {
      notify("操作失败", String(e.message || e));
    } finally {
      setBusyId("");
    }
  };

  return h(
    "div",
    null,
    h(
      DFL.PanelSection,
      { title: "盖世助手 · WinBox" },
      h(
        DFL.PanelSectionRow,
        null,
        h(
          DFL.ButtonItem,
          {
            layout: "below",
            description: `已解压 ${games.length} 款游戏 · 待解压 ${archives.length} 个压缩包`,
            onClick: () => {
              DFL.Navigation.CloseSideMenus();
              DFL.Navigation.Navigate(WINBOX_ROUTE);
            },
          },
          "打开完整管理界面"
        )
      ),
      h(
        DFL.PanelSectionRow,
        null,
        h(DFL.ButtonItem, { layout: "below", onClick: refresh }, "刷新状态")
      )
    ),
    extractState.status === "running"
      ? h(
          DFL.PanelSection,
          { title: "正在后台解压" },
          h(
            DFL.PanelSectionRow,
            null,
            h(
              DFL.Field,
              {
                label: extractState.gameName || "解压中",
                description: extractState.message || "",
              }
            )
          )
        )
      : null,
    h(
      DFL.PanelSection,
      { title: `已解压游戏 (${games.length})` },
      games.length === 0
        ? h(
            DFL.PanelSectionRow,
            null,
            h(DFL.Field, { label: "暂无游戏", description: "请打开完整管理界面解压压缩包" })
          )
        : games.map((g) => {
            const dup = g.duplicateCount || 0;
            const desc =
              dup > 1
                ? `⚠️ Steam 中有 ${dup} 个重复项 · 请去完整页清理`
                : dup === 1
                ? `✅ 已入库 · Proton: ${g.meta.protonTool || "proton_experimental"}`
                : `未入库 · ${g.exes.length} 个 exe`;
            return h(
              DFL.PanelSectionRow,
              { key: g.gameDir },
              h(
                DFL.ButtonItem,
                {
                  layout: "below",
                  disabled: busyId === g.gameDir,
                  description: desc,
                  onClick: () => handleQuickImport(g),
                },
                dup > 0 ? `同步配置: ${g.meta.name}` : `一键入库: ${g.meta.name}`
              )
            );
          })
    )
  );
}

function GamesTabPage() {
  const [games, setGames] = useState([]);
  const [protons, setProtons] = useState([]);
  const [selectedExeByGame, setSelectedExeByGame] = useState({});
  const [selectedProtonByGame, setSelectedProtonByGame] = useState({});
  const [busyGame, setBusyGame] = useState("");

  const loadGames = useCallback(async () => {
    const [gameList, protonList] = await Promise.all([rpc.listGames(), rpc.listProtons()]);
    setGames(gameList || []);
    setProtons(protonList || []);
    const exeMap = {};
    const protonMap = {};
    (gameList || []).forEach((g) => {
      exeMap[g.gameDir] = g.meta.exe || (g.exes[0] && g.exes[0].fullPath) || "";
      protonMap[g.gameDir] = g.meta.protonTool || "proton_experimental";
    });
    setSelectedExeByGame(exeMap);
    setSelectedProtonByGame(protonMap);
  }, []);

  useEffect(() => {
    loadGames();
  }, [loadGames]);

  const handleImportOrUpdate = async (game) => {
    const exePath = selectedExeByGame[game.gameDir] || game.meta.exe;
    const matchedExe = game.exes.find((x) => x.fullPath === exePath);
    const startDir = matchedExe ? matchedExe.startDir : game.gameDir;
    const protonTool = selectedProtonByGame[game.gameDir] || "proton_experimental";
    if (!exePath) {
      notify("WinBox", "请先选择一个 .exe 启动程序");
      return;
    }
    setBusyGame(game.gameDir);
    try {
      const res = await importOrUpdateGame(game, exePath, startDir, protonTool, game.meta.launchOptions || "");
      if (res.wasExisting) {
        notify("已在 Steam 中（未重复导入）", `已更新 ${game.meta.name} 的名称与 Proton 设置`);
      } else {
        notify("Steam 入库成功", `${game.meta.name} (AppID: ${res.appId})`);
      }
      await loadGames();
    } catch (e) {
      notify("操作失败", String(e.message || e));
    } finally {
      setBusyGame("");
    }
  };

  const handleCleanup = async (game) => {
    setBusyGame(game.gameDir);
    try {
      const removed = await cleanupDuplicateShortcuts(game);
      notify("清理完成", `已移除 ${removed} 个重复快捷方式，保留 1 个`);
      await loadGames();
    } catch (e) {
      notify("清理失败", String(e.message || e));
    } finally {
      setBusyGame("");
    }
  };

  const handleRunExeInPrefix = async (game, exePath) => {
    if (!game.meta.appId) {
      notify("请先添加到 Steam", "需要先入库生成独立 Proton 前缀");
      return;
    }
    const protonTool = selectedProtonByGame[game.gameDir] || game.meta.protonTool || "proton_experimental";
    const res = await rpc.runInPrefix(game.meta.appId, exePath, protonTool);
    if (res.ok) {
      notify("已在前缀中启动", res.message);
    } else {
      notify("启动失败", res.error || "未知错误");
    }
  };

  const handleDeleteGame = async (game) => {
    const res = await rpc.deleteGame(game.gameDir);
    if (res.ok) {
      const apps = window.SteamClient && window.SteamClient.Apps;
      if (apps && apps.RemoveShortcut) {
        const toRemove = (game.steamShortcuts || []).map((s) => s.appId);
        if (res.appId && !toRemove.includes(res.appId)) toRemove.push(res.appId);
        for (const id of toRemove) {
          try {
            await apps.RemoveShortcut(id);
          } catch (_) {}
        }
      }
      notify("已删除", game.meta.name);
      await loadGames();
    } else {
      notify("删除失败", res.error || "未知错误");
    }
  };

  const protonOptions = protons.map((p) => ({ data: p.id, label: p.label }));

  return h(
    DFL.DialogBody,
    null,
    h(
      DFL.DialogControlsSection,
      null,
      h(
        DFL.ButtonItem,
        { layout: "below", onClick: loadGames },
        `刷新游戏列表（共 ${games.length} 款）`
      )
    ),
    games.length === 0
      ? h(
          DFL.DialogControlsSection,
          null,
          h(DFL.Field, {
            label: "暂无已解压的 Windows 游戏",
            description: "请切换到左侧“压缩包解压”页，先将 .001 / .zip / .7z 解压到游戏库",
          })
        )
      : games.map((g) => {
          const dup = g.duplicateCount || 0;
          const statusText =
            dup > 1
              ? `⚠️ 检测到 ${dup} 个重复快捷方式`
              : dup === 1
              ? `✅ 已入库 (AppID: ${g.meta.appId})`
              : "未入库";
          const exeOptions = g.exes.map((x) => ({ data: x.fullPath, label: x.relPath }));
          const utilExes = g.exes.filter((x) => x.isInstaller || x.isUtility);

          return h(
            DFL.DialogControlsSection,
            { key: g.gameDir },
            h(DFL.DialogControlsSectionHeader, null, `${g.meta.name || g.folderName}  ·  ${statusText}`),
            exeOptions.length > 0
              ? h(DFL.DropdownItem, {
                  label: "主启动程序 (.exe)",
                  rgOptions: exeOptions,
                  selectedOption: selectedExeByGame[g.gameDir],
                  onChange: (opt) => setSelectedExeByGame((prev) => ({ ...prev, [g.gameDir]: opt.data })),
                })
              : h(DFL.Field, { label: "主启动程序", description: "目录内未发现 .exe 文件" }),
            protonOptions.length > 0
              ? h(DFL.DropdownItem, {
                  label: "Proton 兼容层",
                  rgOptions: protonOptions,
                  selectedOption: selectedProtonByGame[g.gameDir],
                  onChange: (opt) => setSelectedProtonByGame((prev) => ({ ...prev, [g.gameDir]: opt.data })),
                })
              : null,
            h(
              DFL.ButtonItem,
              {
                layout: "below",
                disabled: busyGame === g.gameDir,
                description:
                  dup > 0
                    ? "已存在快捷方式，点击仅更新名称与 Proton，不会重复创建"
                    : "添加为非 Steam 游戏并自动设置所选 Proton",
                onClick: () => handleImportOrUpdate(g),
              },
              dup > 0 ? "更新 Steam 名称与 Proton 设置" : "一键添加到 Steam"
            ),
            dup > 1
              ? h(
                  DFL.ButtonItem,
                  {
                    layout: "below",
                    disabled: busyGame === g.gameDir,
                    description: `保留 1 个快捷方式并自动移除多余的 ${dup - 1} 个重复项`,
                    onClick: () => handleCleanup(g),
                  },
                  `清理重复快捷方式（移除 ${dup - 1} 个）`
                )
              : null,
            utilExes.slice(0, 2).map((u) =>
              h(
                DFL.ButtonItem,
                {
                  key: u.fullPath,
                  layout: "below",
                  description: "在当前游戏的 Steam Proton 前缀中运行此安装器/运行库",
                  onClick: () => handleRunExeInPrefix(g, u.fullPath),
                },
                `前缀内运行: ${u.name}`
              )
            ),
            h(
              DFL.ButtonItem,
              {
                layout: "below",
                onClick: () =>
                  DFL.showModal(
                    h(DFL.ConfirmModal, {
                      strTitle: "确认删除游戏",
                      strDescription: `确定删除 ${g.meta.name}（${g.gameDir}）及对应的 Steam 快捷方式？`,
                      onOK: () => handleDeleteGame(g),
                    })
                  ),
              },
              "删除游戏文件与快捷方式"
            )
          );
        })
  );
}

function ArchivesTabPage() {
  const [archives, setArchives] = useState([]);
  const [extractState, setExtractState] = useState({ status: "idle", progress: 0, message: "" });
  const [customFolder, setCustomFolder] = useState("");
  const [password, setPassword] = useState("");

  const loadArchives = useCallback(async () => {
    const [archList, st] = await Promise.all([
      rpc.scanArchives(customFolder.trim() || null),
      rpc.getExtractStatus(),
    ]);
    setArchives(archList || []);
    setExtractState(st || { status: "idle", progress: 0, message: "" });
  }, [customFolder]);

  useEffect(() => {
    loadArchives();
  }, [loadArchives]);

  useEffect(() => {
    if (extractState.status !== "running") return;
    const timer = setInterval(async () => {
      const st = await rpc.getExtractStatus();
      setExtractState(st);
      if (st.status !== "running") {
        clearInterval(timer);
        await loadArchives();
        if (st.status === "done") {
          notify("WinBox 解压完成", `${st.gameName}: ${st.message}`);
        } else if (st.status === "error") {
          notify("WinBox 解压失败", st.message);
        }
      }
    }, 1000);
    return () => clearInterval(timer);
  }, [extractState.status, loadArchives]);

  const handleExtract = async (item) => {
    const res = await rpc.startExtract(item.path, item.gameName, password);
    if (!res.ok) {
      notify("WinBox", res.error || "启动解压失败");
    } else {
      setExtractState({
        status: "running",
        progress: 5,
        gameName: item.gameName,
        message: "正在启动解压...",
      });
    }
  };

  return h(
    DFL.DialogBody,
    null,
    extractState.status === "running"
      ? h(
          DFL.DialogControlsSection,
          null,
          h(DFL.DialogControlsSectionHeader, null, "正在解压"),
          h(DFL.Field, {
            label: extractState.gameName || "解压中",
            description: extractState.message || "",
          })
        )
      : null,
    h(
      DFL.DialogControlsSection,
      null,
      h(DFL.DialogControlsSectionHeader, null, "解压设置"),
      h(DFL.TextField, {
        label: "解压密码（无密码留空）",
        value: password,
        onChange: (e) => setPassword(e.target.value),
      }),
      h(DFL.TextField, {
        label: "自定义扫描目录（留空则扫描 Downloads）",
        value: customFolder,
        onChange: (e) => setCustomFolder(e.target.value),
      }),
      h(
        DFL.ButtonItem,
        { layout: "below", onClick: loadArchives },
        `重新扫描压缩包（发现 ${archives.length} 个）`
      )
    ),
    h(
      DFL.DialogControlsSection,
      null,
      h(DFL.DialogControlsSectionHeader, null, "可解压的压缩包 / 分卷"),
      archives.length === 0
        ? h(DFL.Field, {
            label: "未发现压缩包",
            description: "请将 .001 / .zip / .7z / .rar 文件放入 ~/Downloads",
          })
        : archives.map((item) =>
            h(
              DFL.ButtonItem,
              {
                key: item.path,
                layout: "below",
                disabled: extractState.status === "running",
                description: `${item.name} · ${item.isSplit ? `分卷 ${item.partsCount} 个` : "单文件"} · ${formatBytes(item.sizeBytes)}`,
                onClick: () => handleExtract(item),
              },
              `解压到游戏库: ${item.gameName}`
            )
          )
    )
  );
}

function FullManagerPage() {
  return h(DFL.SidebarNavigation, {
    title: "WinBox 盖世助手",
    showTitle: true,
    pages: [
      {
        title: "已解压游戏",
        content: h(GamesTabPage, null),
        route: "/winbox/games",
      },
      {
        title: "压缩包解压",
        content: h(ArchivesTabPage, null),
        route: "/winbox/archives",
      },
    ],
  });
}

const definePlugin = (fn) => () => fn();

var index = definePlugin(() => {
  api.routerHook.addRoute(WINBOX_ROUTE, FullManagerPage, { exact: true });
  return {
    name: "WinBox 盖世助手",
    titleView: h("div", { className: DFL.staticClasses.Title }, "WinBox 盖世助手"),
    content: h(QuickPanel, null),
    icon: h("span", { style: { fontWeight: "bold", fontSize: "14px" } }, "W"),
    onDismount() {
      api.routerHook.removeRoute(WINBOX_ROUTE);
    },
  };
});

export { index as default };
