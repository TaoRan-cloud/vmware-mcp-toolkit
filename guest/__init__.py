"""随包发布的客户机脚本目录。

这里的文件由 vmcore / vmtunnel 在宿主机读取后发布到共享盘，
在客户机执行；加 __init__.py 使 setuptools 能把它们打进 wheel。
"""
