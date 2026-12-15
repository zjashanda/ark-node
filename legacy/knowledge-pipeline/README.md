> RETIRED: This directory is archived. Do not use it for new writes.
>
> 旧 `POST /v1/proposals` 通道已退役（服务端返回 410）。新知识必须：
> 1. 由平台任务（Issue/Run）驱动；
> 2. 经 8090 batch/seal 上传；
> 3. 由 8091 创建 extraction-job，编修 claim 后产出 candidate；
> 4. 经 review / promotion 服务审核入库。
>
> 本目录脚本仅作历史参考，入口已被硬性禁用。
