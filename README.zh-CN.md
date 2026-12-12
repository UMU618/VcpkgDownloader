# Vcpkg 资产下载器

众所周知，在中国大陆，稣使用 vcpkg 时，经常会因为资产下载缓慢，甚至失败，造成巨大的心灵创伤。

稣做了一些努力，比如把 downloads 目录重定向到 NAS 上，让多人下载过的资产能共用，减少重复下载。

1. https://github.com/microsoft/vcpkg-tool/issues/1749#issuecomment-4327341992
2. https://github.com/UMU618/vcpkg-tool/tree/move_tools_dir_to_root

本工具更是一步到位，可以船部下载，做缓存服务。

## 功能

```
usage: VcpkgDownloader.py [-h] [--root ROOT] [--port PORT] [--all-urls] [--all-platforms] [--download | --verify] [--stats]
```

具体一些辅助性开关可以用 `-h` 查看，下面只列举功能。

### 1. 枚举资产 URL

默认，无需参数：

```
python .\VcpkgDownloader.py
```

运行结果参考：

```
3fd     faburaya-3fd-3a0fe606268721d1560b88dcca8647c67c0b275c.tar.gz    https://github.com/faburaya/3fd/archive/3a0fe606268721d1560b88dcca8647c67c0b275c.tar.gz
abcmake an-dr-abcmake-v6.4.0.tar.gz     https://github.com/an-dr/abcmake/archive/v6.4.0.tar.gz
ableton-link    Ableton-link-Link-4.1.1.tar.gz  https://github.com/Ableton/link/archive/Link-4.1.1.tar.gz
abseil  abseil-abseil-cpp-20260107.1.tar.gz     https://github.com/abseil/abseil-cpp/archive/20260107.1.tar.gz
```
### 2. 统计

```
python .\VcpkgDownloader.py --stats
```

运行结果的最后一行参考：

```
ports=2929 triplet=x64-windows assets=2860 printed=2860
```

### 3. 校验

```
python .\VcpkgDownloader.py --verify
```

运行结果参考：

```
OK      abseil-abseil-cpp-20260107.1.tar.gz
OK      LICENSE.txt
BAD     gni-to-cmake.py expected=cf9dab1b59cd44b9ce05a2dc4636115e770dfe7d5cfbd90c3fef659628ac8155c57b866480f7cfe9a0afeb31ff5ce5eed74473f386120a7fc5910e8b032bd61d   actual=9da35caf2db2e849d6cc85721ba0b77eee06b6f65a7c5314fb80483db4949b0b6e9bf4b2d4fc63613665629b24e9b052e03fb1451b09313d881297771a4f2736
OK      include_CMakeLists.txt
OK      apr-1.7.6.tar.bz2
OK      apr-util-1.6.3.tar.bz2
OK      adishavit-argh-v1.3.2.tar.gz
OK      avro-src-1.12.2.tar.gz
```

**注意**：部分文件较大，校验会比较慢，请耐心等待。

### 4. 下载

```
python .\VcpkgDownloader.py --download
```
