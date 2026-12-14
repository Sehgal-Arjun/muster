/** The home directory as ~, the way a person would write it. */
export function display(path: string): string {
  return path.replace(/^\/Users\/[^/]+/, "~");
}

/** The folder a file is in, for reading rather than for opening. */
export function folderOf(path: string): string {
  return display(path.slice(0, path.lastIndexOf("/")) || "/");
}
