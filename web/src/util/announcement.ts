const storageKey = (name: string) => `ksing:closed-announcement:${name}`

export function closedAnnouncementVersion(name: string): string | null {
  try {
    return sessionStorage.getItem(storageKey(name))
  } catch {
    return null
  }
}

export function setClosedAnnouncementVersion(name: string, version?: string) {
  try {
    if (version) sessionStorage.setItem(storageKey(name), version)
    else sessionStorage.removeItem(storageKey(name))
  } catch {
    // Some browser profiles disable storage. In-memory dismissal still works.
  }
}
