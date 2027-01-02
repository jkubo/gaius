# Gaius 0.6.1

**0.6.0 with corrected package metadata. The code is the same.**

0.6.0 was released on GitHub but never uploaded to PyPI, so 0.6.1 is the first
version of this line you can install from there. For what the 0.6 line brings,
see the [0.6.0 release notes](release-0.6.0.md).

## Changed

- The author contact in the package metadata is now a GitHub address that does
  not receive mail. To reach the maintainer, open an
  [issue](https://github.com/jkubo/gaius/issues).
- Install commands, the plugin and the session-start hook point to 0.6.1.

## Upgrade

```sh
python -m pip install --upgrade 'gaius-memory==0.6.1'
```

Coming from 0.5.0, follow the steps in the
[0.6.0 release notes](release-0.6.0.md#upgrade-from-050) first. From 0.6.0
there is nothing else to do.
