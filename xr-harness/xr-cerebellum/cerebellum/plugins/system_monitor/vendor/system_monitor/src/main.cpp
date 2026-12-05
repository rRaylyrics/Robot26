/**
 * @brief System Monitor Main Function
 * @author Marcus Wu
 * @date 2025-12-09
 */
#include "app.h"

int main(int argc, char* argv[])
{
    auto& app = SystemMonitorApplication::GetInstance();

    if (!app.Init(argc, argv))
    {
        return -1;
    }

    app.Exec();
    app.Shutdown();

    return 0;
}