import { mount } from '@vue/test-utils';
import { expect,it } from 'vitest';
import VlaNegotiation from '../src/components/VlaNegotiation.vue';
import type { VlaCompatibility } from '../src/api';

const rejected: VlaCompatibility = {backend_id:'model',label:'2606 init-EE',compatible:false,status:'unsupported',
  summary:'缺少同次采集的初始末端参考',verification:'declaration_only',
  reasons:[{code:'reset_reference_missing',message:'缺少同次采集的初始末端参考'}],conversions:[],
  model:{input:{views:['camera_front'],pose_reference:'init_ee_pose'},output:{arms:2,dimensions:14}},
  machine:{drive_modes:[{instance_id:'a',capability:'follow_trajectory'},{instance_id:'b',capability:'follow_trajectory'}]}};

it('shows why the current robot is rejected and the model/driver contracts', () => {
  const wrapper=mount(VlaNegotiation,{props:{matches:[rejected],empty:true}});
  expect(wrapper.find('details').attributes('open')).toBeDefined();
  expect(wrapper.text()).toContain('暂不可执行');
  expect(wrapper.text()).toContain(rejected.summary);
  expect(wrapper.text()).toContain('2 臂 · 14 维');
  expect(wrapper.text()).toContain('设备驱动：末端轨迹');
  expect(wrapper.text()).toContain('camera_front');
  wrapper.unmount();
});

it('shows an accepted standard conversion without treating it as motion verification', () => {
  const accepted={...rejected,compatible:true,status:'converted' as const,summary:'可通过标准转换执行',reasons:[],
    conversions:[{code:'calibrated_gripper_range',description:'模型夹爪范围 0～4 转换为设备的 0～1'}]};
  const wrapper=mount(VlaNegotiation,{props:{matches:[accepted],empty:false}});
  expect(wrapper.find('details').attributes('open')).toBeUndefined();
  expect(wrapper.text()).toContain('模型夹爪范围 0～4 转换为设备的 0～1');
  expect(wrapper.text()).toContain('声明协商结果');
  wrapper.unmount();
});
