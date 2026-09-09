#include <iostream>
#include <vector>
#include <algorithm>
using namespace std;

int main() {
    cout << "=== C++ 环境测试 ===" << endl;
    
    // 测试输入输出
    vector<int> nums = {3, 1, 4, 1, 5, 9, 2, 6};
    sort(nums.begin(), nums.end());
    
    cout << "排序结果: ";
    for (int num : nums) {
        cout << num << " ";
    }
    cout << endl;
    
    // 测试函数
    auto sum = [](const vector<int>& v) {
        int s = 0;
        for (int x : v) s += x;
        return s;
    };
    
    cout << "数组求和: " << sum(nums) << endl;
    cout << "=== 测试通过！===" << endl;
    
    return 0;
}