/* SPDX-License-Identifier: BSD-2-Clause */
/* Copyright (c) 2026 EmberBSD contributors. */

/*
 * A kernel shebang cannot select an interpreter relative to the script.
 * Install one copy of this executable under each SDK command name. Locate
 * the matching dispatch file before invoking the SDK shell, without PATH.
 */

#include <sys/types.h>
#include <sys/stat.h>

#ifdef __APPLE__
#include <mach-o/dyld.h>
#endif
#include <limits.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <unistd.h>

static int
executable(char *name)
{
	char raw[PATH_MAX];
#ifdef __APPLE__
	uint32_t len = sizeof(raw);

	if (_NSGetExecutablePath(raw, &len) != 0)
		return -1;
#elif defined(__linux__)
	ssize_t len;

	len = readlink("/proc/self/exe", raw, sizeof(raw));
	if (len < 0 || (size_t)len >= sizeof(raw))
		return -1;
	raw[len] = '\0';
#else
#error Unsupported native SDK platform
#endif
	return realpath(raw, name) == NULL ? -1 : 0;
}

int
main(int argc, char **argv)
{
	char file[PATH_MAX], root[PATH_MAX], script[PATH_MAX], shell[PATH_MAX];
	char **args, *slash;
	struct stat st;
	int n;

	if (executable(file) < 0)
		goto fail;
	memcpy(root, file, strlen(file) + 1);
	while ((slash = strrchr(root, '/')) != NULL && slash != root) {
		*slash = '\0';
		n = snprintf(script, sizeof(script),
		    "%s/libexec/emberbsd-commands%s.run", root,
		    file + strlen(root));
		if (n < 0 || (size_t)n >= sizeof(script))
			continue;
		if (lstat(script, &st) != 0 || !S_ISREG(st.st_mode))
			continue;
		n = snprintf(shell, sizeof(shell), "%s/bin/mksh", root);
		if (n < 0 || (size_t)n >= sizeof(shell))
			goto fail;
		args = calloc((size_t)argc + 3, sizeof(*args));
		if (args == NULL)
			goto fail;
		args[0] = shell;
		args[1] = script;
		args[2] = root;
		memcpy(args + 3, argv + 1, (size_t)argc * sizeof(*args));
		execv(shell, args);
		goto fail;
	}
fail:
	fprintf(stderr, "Cannot start SDK command %s\n", argv[0]);
	return 126;
}
