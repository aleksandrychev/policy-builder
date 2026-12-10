// Windows picks up a new PATH only in newly started programs.
export const afterInstallingGit = () => (/Win/.test(navigator.platform) ? ' Once git is installed, restart Policy Builder.' : '');
