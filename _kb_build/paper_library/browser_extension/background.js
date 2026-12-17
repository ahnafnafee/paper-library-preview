const api = globalThis.browser ?? globalThis.chrome;

async function openSaveDialog(tab) {
  const ticket = crypto.randomUUID();
  const url = api.runtime.getURL(`save.html#${ticket}`);
  // Keep signed PDF URLs out of the extension page URL and browser history.
  await api.storage.session.set({
    [ticket]: {
      url: /^(https?|file):/i.test(tab.url ?? "") ? tab.url : "",
      title: tab.title ?? "",
      created: Date.now(),
    },
  });
  try {
    await api.windows.create({url, type: "popup", width: 490, height: 480});
  } catch {
    try {
      await api.tabs.create({url});
    } catch {
      await api.storage.session.remove(ticket);
    }
  }
}

api.action.onClicked.addListener(openSaveDialog);
